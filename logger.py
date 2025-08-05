#!/usr/bin/env python3
"""
Blackbox Serial Logger with Web Interface
시리얼 포트 자동감지, 웹 인터페이스, DB 연동 기능이 포함된 향상된 로거
"""

import argparse, csv, os, struct, sys, time, json, threading
from datetime import datetime, timedelta, timezone
from collections import deque
from pathlib import Path
import serial
from flask import Flask, render_template, request, jsonify, Response
from port_manager import SerialPortManager

# === 프로토콜 상수 ===
STX = b"\xAA\x55"
ETX = 0x0D
TYPE_REQ_MASTER = 0x01
TYPE_REQ_SLAVE = 0x02
CMD_DATA = 0x10
DATA_LEN = 53
DATA_FMT = '<6B 6f B H H B B 4f'  # Little-endian
FIELDS = ['year','month','day','hour','min','sec',
          'latitude','longitude','speed','roll','pitch','temperature',
          'humidity','smoke','tvoc','status','net_opt',
          'battery','spareA','spareB','spareC']
YEAR_BASE = 2000

# === 전역 변수 ===
app = Flask(__name__)
logger_thread = None
logger_running = False
recent_data = deque(maxlen=20)  # 최근 20개 데이터 저장
logger_status = {
    'connected': False,
    'last_update': None,
    'data_count': 0,
    'current_port': None,
    'error_message': None
}
config_lock = threading.Lock()
current_config = {
    'port': None,
    'baud': 38400,
    'device_id': 0,
    'interval': 1.0,
    'timeout': 1.5,
    'outdir': '/var/log/blackbox',
    'roll_minutes': 5,
    'save_start_time': '00:00',
    'vtt_move_dir': None,
    'db_url': None,
    'symlink_current': True,
    'flush_every': 1,
    'fsync': False
}

def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS 계산"""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF

def build_request(device_id: int) -> bytes:
    """요청 패킷 생성"""
    hdr = bytearray()
    hdr += STX
    hdr += bytes([TYPE_REQ_MASTER, CMD_DATA])
    hdr += struct.pack('<H', device_id)
    hdr += struct.pack('<H', 0)  # LEN=0
    crc = crc16_modbus(hdr[2:])
    return bytes(hdr) + struct.pack('<H', crc) + bytes([ETX])

def read_exact(ser, n, timeout):
    """정확한 바이트 수만큼 읽기"""
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n:
        remain = max(0.0, deadline - time.monotonic())
        if remain == 0.0:
            break
        ser.timeout = remain
        chunk = ser.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)

def sync_to_stx(ser, timeout=1.0):
    """STX 동기화"""
    deadline = time.monotonic() + timeout
    prev = None
    while time.monotonic() < deadline:
        ser.timeout = max(0.1, deadline - time.monotonic())
        b = ser.read(1)
        if not b:
            continue
        if prev == STX[0] and b[0] == STX[1]:
            return True
        prev = b[0]
    return False

class RollingWriters:
    """시간 기반 롤링 파일 작성기"""
    def __init__(self, outdir, roll_min=5, symlink_current=False, flush_every=1, fsync=False, vtt_move_dir=None):
        self.outdir = Path(outdir)
        self.roll_min = roll_min
        self.symlink_current = symlink_current
        self.flush_every = flush_every
        self.fsync = fsync
        self.vtt_move_dir = Path(vtt_move_dir) if vtt_move_dir else None
        
        self.csv = None
        self.vtt = None
        self.current_csv_path = None
        self.current_vtt_path = None
        self.lines_since_flush = 0
        
        # 출력 디렉토리 생성
        self.outdir.mkdir(parents=True, exist_ok=True)

    def _close(self):
        """현재 파일들 닫기"""
        if self.csv:
            self.csv.close()
            self.csv = None
        if self.vtt:
            self.vtt.close()
            self.vtt = None

    def _get_file_path(self, dt: datetime, ext: str):
        """파일 경로 생성"""
        year_month_day = self.outdir / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}"
        year_month_day.mkdir(parents=True, exist_ok=True)
        
        # 롤링 시간 계산
        slot = (dt.hour * 60 + dt.minute) // self.roll_min
        slot_start_min = slot * self.roll_min
        slot_hour = slot_start_min // 60
        slot_min = slot_start_min % 60
        
        filename = f"{dt.year:04d}{dt.month:02d}{dt.day:02d}_{slot_hour:02d}{slot_min:02d}.{ext}"
        return year_month_day / filename

    def maybe_rotate(self, dt: datetime):
        """필요시 파일 로테이션"""
        csv_path = self._get_file_path(dt, "csv")
        vtt_path = self._get_file_path(dt, "vtt")
        
        if csv_path != self.current_csv_path:
            # 이전 VTT 파일 이동 (파일 닫기 전에 수행)
            old_vtt_path = self.current_vtt_path
            
            self._close()
            
            # 이전 VTT 파일을 지정된 폴더로 이동
            if old_vtt_path and self.vtt_move_dir and old_vtt_path.exists():
                self._move_vtt_file(old_vtt_path)
            
            # CSV 파일 열기
            self.csv = open(csv_path, "a", newline="", encoding="utf-8")
            csv_writer = csv.DictWriter(self.csv, fieldnames=['device_time', 'timestamp_utc'] + FIELDS)
            if csv_path.stat().st_size == 0:
                csv_writer.writeheader()
            self.csv_writer = csv_writer
            self.current_csv_path = csv_path
            
            # VTT 파일 열기
            self.vtt = open(vtt_path, "a", encoding="utf-8")
            if vtt_path.stat().st_size == 0:
                self.vtt.write("WEBVTT\n\n")
            self.current_vtt_path = vtt_path
            
            # 심볼릭 링크 업데이트
            if self.symlink_current:
                self._update_symlinks()

    def _move_vtt_file(self, vtt_path):
        """완료된 VTT 파일을 지정된 폴더로 이동"""
        try:
            # 대상 폴더 생성
            self.vtt_move_dir.mkdir(parents=True, exist_ok=True)
            
            # 대상 파일 경로 생성
            target_path = self.vtt_move_dir / vtt_path.name
            
            # 파일이 이미 존재하면 번호를 붙여서 새로운 이름 생성
            counter = 1
            while target_path.exists():
                name_part = vtt_path.stem
                target_path = self.vtt_move_dir / f"{name_part}_{counter}.vtt"
                counter += 1
            
            # 파일 이동
            import shutil
            shutil.move(str(vtt_path), str(target_path))
            print(f"[info] VTT 파일 이동됨: {vtt_path.name} → {target_path}")
            
        except Exception as e:
            print(f"[warn] VTT 파일 이동 실패: {vtt_path} → {self.vtt_move_dir}, 오류: {e}", file=sys.stderr)

    def _update_symlinks(self):
        """current.csv, current.vtt 심볼릭 링크 업데이트"""
        try:
            csv_link = self.outdir / "current.csv"
            vtt_link = self.outdir / "current.vtt"
            
            if csv_link.exists() or csv_link.is_symlink():
                csv_link.unlink()
            if vtt_link.exists() or vtt_link.is_symlink():
                vtt_link.unlink()
                
            csv_link.symlink_to(os.path.relpath(self.current_csv_path, self.outdir))
            vtt_link.symlink_to(os.path.relpath(self.current_vtt_path, self.outdir))
        except Exception as e:
            print(f"[warn] 심볼릭 링크 생성 실패: {e}", file=sys.stderr)

    def write_row(self, device_id: int, row: dict, dt: datetime):
        """데이터 행 작성"""
        if not self.csv or not self.vtt:
            return
            
        try:
            # CSV 작성
            self.csv_writer.writerow(row)
            
            # VTT 작성 (자막 형식)
            timestamp = dt.strftime("%H:%M:%S.%f")[:-3]
            next_timestamp = (dt + timedelta(seconds=1)).strftime("%H:%M:%S.%f")[:-3]
            
            self.vtt.write(f"{timestamp} --> {next_timestamp}\n")
            self.vtt.write(f"Device {device_id}: ")
            self.vtt.write(f"GPS({row['latitude']:.6f},{row['longitude']:.6f}) ")
            self.vtt.write(f"Temp:{row['temperature']:.1f}°C ")
            self.vtt.write(f"Speed:{row['speed']:.1f}\n\n")
            
            self.lines_since_flush += 1
            
            # 주기적 플러시
            if self.lines_since_flush >= self.flush_every:
                self._flush()
        except Exception as e:
            print(f"[warn] 데이터 작성 실패: {e}", file=sys.stderr)

    def _flush(self):
        """버퍼 플러시"""
        if self.csv and self.vtt:
            try:
                self.csv.flush()
                self.vtt.flush()
                if self.fsync:
                    os.fsync(self.csv.fileno())
                    os.fsync(self.vtt.fileno())
            except Exception as e:
                print(f"[warn] 플러시 실패: {e}", file=sys.stderr)
            self.lines_since_flush = 0

    def close(self):
        """리소스 정리"""
        self._close()

class DatabaseConnector:
    """데이터베이스 연결 관리"""
    def __init__(self, db_url=None):
        self.db_url = db_url
        self.connection = None
        self._setup_connection()

    def _setup_connection(self):
        """DB 연결 설정"""
        if not self.db_url:
            return
            
        try:
            if self.db_url.startswith('mysql://'):
                import pymysql
                # MySQL 연결 파라미터 파싱 및 연결
                # 실제 구현 시 URL 파싱 로직 추가 필요
                pass
            elif self.db_url.startswith('postgresql://'):
                import psycopg2
                # PostgreSQL 연결
                pass
            elif self.db_url.startswith('sqlite://'):
                import sqlite3
                # SQLite 연결
                pass
            else:
                print(f"[warn] 지원되지 않는 DB URL: {self.db_url}", file=sys.stderr)
        except ImportError as e:
            print(f"[warn] DB 드라이버 미설치: {e}", file=sys.stderr)
        except Exception as e:
            print(f"[warn] DB 연결 실패: {e}", file=sys.stderr)

    def insert_data(self, data):
        """데이터 삽입"""
        if not self.connection:
            return False
        try:
            # DB별 삽입 로직 구현
            # 예시: INSERT INTO blackbox_data VALUES (...)
            return True
        except Exception as e:
            print(f"[warn] DB 삽입 실패: {e}", file=sys.stderr)
            return False

def logger_worker():
    """백그라운드 로거 스레드"""
    global logger_running, logger_status, recent_data, current_config
    
    print("[info] 로거 스레드 시작")
    port_manager = SerialPortManager()
    
    while logger_running:
        try:
            with config_lock:
                config = current_config.copy()
            
            # 포트 선택
            if not config['port']:
                config['port'] = port_manager.auto_detect_best_port()
                if not config['port']:
                    logger_status.update({
                        'connected': False,
                        'error_message': '사용 가능한 포트를 찾을 수 없음'
                    })
                    time.sleep(5)
                    continue

            # 파일 작성기 및 DB 커넥터 초기화
            writers = RollingWriters(
                config['outdir'], 
                config['roll_minutes'], 
                config['symlink_current'], 
                config['flush_every'], 
                config['fsync'],
                config['vtt_move_dir']
            )
            db_connector = DatabaseConnector(config['db_url'])
            
            logger_status.update({
                'connected': True,
                'current_port': config['port'],
                'error_message': None
            })
            
            # 시리얼 통신 시작
            with serial.Serial(
                config['port'], 
                baudrate=config['baud'],
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, 
                stopbits=serial.STOPBITS_ONE
            ) as ser:
                
                while logger_running:
                    t0 = time.monotonic()
                    
                    try:
                        # 요청 전송
                        ser.write(build_request(config['device_id']))
                        ser.flush()
                        
                        # STX 동기화
                        if sync_to_stx(ser, config['timeout']):
                            # 응답 읽기
                            resp = read_exact(ser, 6, config['timeout'])
                            if len(resp) == 6:
                                resp_type, resp_cmd, resp_dev_id, resp_len = struct.unpack('<BBHH', resp)
                                if resp_type == TYPE_REQ_SLAVE and resp_cmd == CMD_DATA and resp_len == DATA_LEN:
                                    # 데이터 + CRC + ETX 읽기
                                    tail = read_exact(ser, DATA_LEN + 3, config['timeout'])
                                    if len(tail) == DATA_LEN + 3:
                                        data_part = tail[:DATA_LEN]
                                        crc_bytes = tail[DATA_LEN:DATA_LEN+2]
                                        etx_byte = tail[DATA_LEN+2]
                                        
                                        # CRC 검증
                                        expected_crc = crc16_modbus(resp + data_part)
                                        received_crc = struct.unpack('<H', crc_bytes)[0]
                                        
                                        if received_crc == expected_crc and etx_byte == ETX:
                                            # 데이터 파싱
                                            values = struct.unpack(DATA_FMT, data_part)
                                            row = {}
                                            for i, field in enumerate(FIELDS):
                                                row[field] = values[i]
                                            
                                            # 년도 보정
                                            row['year'] += YEAR_BASE
                                            
                                            # 장비 시간 그대로 저장 (표시용)
                                            device_time_str = f"{row['year']:04d}-{row['month']:02d}-{row['day']:02d} {row['hour']:02d}:{row['min']:02d}:{row['sec']:02d}"
                                            row['device_time'] = device_time_str
                                            
                                            # UTC 시간 생성 (파일 로테이션용)
                                            device_utc = datetime(
                                                row['year'], 
                                                row['month'], 
                                                row['day'], 
                                                row['hour'], 
                                                row['min'], 
                                                row['sec'], 
                                                tzinfo=timezone.utc
                                            )
                                            row['timestamp_utc'] = device_utc.isoformat()
                                            
                                            # 파일 로테이션은 UTC 기준
                                            writers.maybe_rotate(device_utc)
                                            writers.write_row(config['device_id'], row, device_utc)
                                            
                                            # DB 저장
                                            if db_connector:
                                                db_connector.insert_data(row)
                                            
                                            # 메모리 버퍼 업데이트
                                            recent_data.appendleft(row)
                                            
                                            # 상태 업데이트
                                            logger_status.update({
                                                'last_update': device_utc.strftime('%H:%M:%S'),
                                                'data_count': logger_status.get('data_count', 0) + 1
                                            })
                                            
                                            print(f"[장비시간: {row['year']:04d}-{row['month']:02d}-{row['day']:02d} "
                                                  f"{row['hour']:02d}:{row['min']:02d}:{row['sec']:02d} UTC] "
                                                  f"lat={row['latitude']:.6f}, lon={row['longitude']:.6f}, "
                                                  f"temp={row['temperature']:.1f}°C")
                    
                    except Exception as e:
                        print(f"[error] 통신 오류: {e}", file=sys.stderr)
                        logger_status['error_message'] = str(e)
                    
                    # 다음 요청까지 대기
                    elapsed = time.monotonic() - t0
                    sleep_time = max(0, config['interval'] - elapsed)
                    if sleep_time > 0:
                        time.sleep(sleep_time)
            
            writers.close()
            
        except Exception as e:
            print(f"[error] 로거 오류: {e}", file=sys.stderr)
            logger_status.update({
                'connected': False,
                'error_message': str(e)
            })
            time.sleep(5)  # 오류 시 잠시 대기 후 재시도

    print("[info] 로거 스레드 종료")

# === Flask 웹 API ===

@app.route('/')
def index():
    """메인 페이지"""
    return render_template('index.html', 
                         config=current_config, 
                         status=logger_status)

@app.route('/api/config', methods=['GET', 'POST'])
def api_config():
    """설정 관리 API"""
    global current_config
    
    if request.method == 'GET':
        return jsonify(current_config)
    
    try:
        data = request.get_json()
        with config_lock:
            # 숫자 필드 변환
            if 'roll_minutes' in data:
                current_config['roll_minutes'] = int(data['roll_minutes'])
            if 'device_id' in data:
                current_config['device_id'] = int(data['device_id'])
            if 'interval' in data:
                current_config['interval'] = float(data['interval'])
            if 'save_start_time' in data:
                current_config['save_start_time'] = data['save_start_time']
            if 'vtt_move_dir' in data:
                current_config['vtt_move_dir'] = data['vtt_move_dir'] if data['vtt_move_dir'].strip() else None
            if 'db_url' in data:
                current_config['db_url'] = data['db_url'] if data['db_url'].strip() else None
        
        return jsonify({'success': True, 'message': '설정이 업데이트되었습니다.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/data')
def api_data():
    """실시간 데이터 API"""
    return jsonify({
        'recent_data': list(recent_data),
        'status': logger_status
    })

@app.route('/api/restart', methods=['POST'])
def api_restart():
    """로거 재시작 API"""
    global logger_thread, logger_running
    
    try:
        # 기존 스레드 정지
        if logger_thread and logger_thread.is_alive():
            logger_running = False
            logger_thread.join(timeout=5)
        
        # 새 스레드 시작
        logger_running = True
        logger_thread = threading.Thread(target=logger_worker, daemon=True)
        logger_thread.start()
        
        return jsonify({'success': True, 'message': '로거가 재시작되었습니다.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/scan-ports', methods=['POST'])
def api_scan_ports():
    """포트 스캔 API"""
    try:
        port_manager = SerialPortManager()
        port_manager.scan_ports()
        port_info = port_manager.get_port_display_info()
        recommended = port_manager.auto_detect_best_port()
        
        return jsonify({
            'success': True,
            'ports': port_info,
            'available_count': len([p for p in port_info if p['available']]),
            'recommended_port': recommended
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/export')
def api_export():
    """데이터 내보내기 API"""
    format_type = request.args.get('format', 'csv')
    
    if format_type == 'csv':
        def generate_csv():
            yield 'device_time,timestamp_utc,' + ','.join(FIELDS) + '\n'
            for row in reversed(recent_data):
                values = [str(row.get(field, '')) for field in ['device_time', 'timestamp_utc'] + FIELDS]
                yield ','.join(values) + '\n'
        
        return Response(
            generate_csv(),
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=blackbox_data.csv'}
        )
    
    return jsonify({'error': 'Unsupported format'}), 400

def main():
    """메인 함수"""
    global logger_thread, logger_running, current_config
    
    # 명령행 인수 파싱
    ap = argparse.ArgumentParser(description="Blackbox Logger with Web Interface")
    ap.add_argument('--port', help='Serial port (auto-detected if not specified)')
    ap.add_argument('--web-port', type=int, default=8080, help='Web server port')
    ap.add_argument('--list-ports', action='store_true', help='List available ports and exit')
    ap.add_argument('--auto-port', action='store_true', help='Automatically select best port')
    ap.add_argument('--baud', type=int, default=38400)
    ap.add_argument('--device-id', type=int, default=0)
    ap.add_argument('--interval', type=float, default=1.0)
    ap.add_argument('--timeout', type=float, default=1.5)
    ap.add_argument('--outdir', default='/var/log/blackbox')
    ap.add_argument('--roll-min', type=int, default=5)
    ap.add_argument('--symlink-current', action='store_true', default=True)
    ap.add_argument('--flush-every', type=int, default=1)
    ap.add_argument('--fsync', action='store_true')
    ap.add_argument('--vtt-move-dir', help='Directory to move completed VTT files')
    ap.add_argument('--db-url', help='Database URL (e.g., mysql://user:pass@localhost/dbname)')
    args = ap.parse_args()
    
    # 포트 목록 표시 및 종료
    if args.list_ports:
        port_manager = SerialPortManager()
        port_manager.scan_ports()
        port_manager.print_port_list()
        return
    
    # 설정 업데이트
    current_config.update({
        'port': args.port,
        'baud': args.baud,
        'device_id': args.device_id,
        'interval': args.interval,
        'timeout': args.timeout,
        'outdir': args.outdir,
        'roll_minutes': args.roll_min,
        'symlink_current': args.symlink_current,
        'flush_every': args.flush_every,
        'fsync': args.fsync,
        'vtt_move_dir': getattr(args, 'vtt_move_dir', None),
        'db_url': args.db_url
    })
    
    # 포트 자동 선택
    if args.auto_port and not current_config['port']:
        port_manager = SerialPortManager()
        current_config['port'] = port_manager.auto_detect_best_port()
        if current_config['port']:
            print(f"자동 선택된 포트: {current_config['port']}")
    
    try:
        # 로거 스레드 시작
        logger_running = True
        logger_thread = threading.Thread(target=logger_worker, daemon=True)
        logger_thread.start()
        
        # 웹 서버 시작
        print(f"🌐 웹 인터페이스: http://localhost:{args.web_port}")
        print("📊 실시간 모니터링과 설정 변경이 가능합니다.")
        app.run(host='0.0.0.0', port=args.web_port, debug=False)
        
    except KeyboardInterrupt:
        print("\n[info] 종료 중...")
    finally:
        logger_running = False
        if logger_thread:
            logger_thread.join(timeout=5)

if __name__ == "__main__":
    main()