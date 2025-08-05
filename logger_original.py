#!/usr/bin/env python3
import argparse, csv, os, struct, sys, time
from datetime import datetime, timedelta, timezone
import serial
from port_manager import SerialPortManager

# --- 프로토콜 상수 ---
STX = b"\xAA\x55"; ETX = 0x0D
TYPE_REQ_MASTER = 0x01; TYPE_REQ_SLAVE = 0x02; CMD_DATA = 0x10
DATA_LEN = 53
DATA_FMT = '<6B 6f B H H B B 4f'  # Little-endian
FIELDS = ['year','month','day','hour','min','sec',
          'latitude','longitude','speed','roll','pitch','temperature',
          'humidity','smoke','tvoc','status','net_opt',
          'battery','spareA','spareB','spareC']
YEAR_BASE = 2000

def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1: crc = (crc >> 1) ^ 0xA001
            else:       crc >>= 1
    return crc & 0xFFFF

def build_request(device_id: int) -> bytes:
    hdr = bytearray()
    hdr += STX
    hdr += bytes([TYPE_REQ_MASTER, CMD_DATA])
    hdr += struct.pack('<H', device_id)
    hdr += struct.pack('<H', 0)  # LEN=0
    crc = crc16_modbus(hdr[2:])
    return bytes(hdr) + struct.pack('<H', crc) + bytes([ETX])

def read_exact(ser, n, timeout):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n:
        remain = max(0.0, deadline - time.monotonic())
        if remain == 0.0: break
        ser.timeout = remain
        chunk = ser.read(n - len(buf))
        if not chunk: break
        buf += chunk
    return bytes(buf)

def sync_to_stx(ser, timeout=1.0):
    deadline = time.monotonic() + timeout
    prev = None
    while time.monotonic() < deadline:
        ser.timeout = max(0.0, deadline - time.monotonic())
        b = ser.read(1)
        if not b: return False
        if prev == 0xAA and b[0] == 0x55: return True
        prev = b[0]
    return False

def read_response(ser, timeout=1.0):
    if not sync_to_stx(ser, timeout): return None
    hdr = read_exact(ser, 6, timeout)  # TYPE CMD DEV LEN
    if len(hdr) != 6: return None
    type_, cmd = hdr[0], hdr[1]
    dev_id, length = struct.unpack('<HH', hdr[2:6])
    if type_ != TYPE_REQ_SLAVE or cmd != CMD_DATA: return None
    data = read_exact(ser, length, timeout)
    if len(data) != length: return None
    tail = read_exact(ser, 3, timeout)  # CRC(2)+ETX(1)
    if len(tail) != 3: return None
    rx_crc, etx = struct.unpack('<HB', tail)
    if etx != ETX: return None
    calc = crc16_modbus(hdr + data)  # TYPE..DATA
    if calc != rx_crc: return None
    if length != DATA_LEN: return None
    return dev_id, data

def parse_data(data: bytes) -> dict:
    vals = struct.unpack(DATA_FMT, data)
    rec = dict(zip(FIELDS, vals))
    try:
        y = YEAR_BASE + rec['year']
        dt = datetime(y, rec['month'], rec['day'], rec['hour'], rec['min'], rec['sec'], tzinfo=timezone.utc)
        rec['timestamp_utc'] = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    except Exception:
        rec['timestamp_utc'] = ''
    return rec

# --- 파일 롤링(UTC, 5분) ---
def floor_to_5min(dt: datetime, roll_min: int) -> datetime:
    m = (dt.minute // roll_min) * roll_min
    return dt.replace(minute=m, second=0, microsecond=0)

def ensure_dir(path):
    os.makedirs(path, exist_ok=True)

def ms_format(td: timedelta) -> str:
    total_ms = int(td.total_seconds()*1000)
    if total_ms < 0: total_ms = 0
    h = total_ms // 3600000; total_ms %= 3600000
    mi = total_ms // 60000;  total_ms %= 60000
    s = total_ms // 1000;    ms = total_ms % 1000
    return f"{h:02d}:{mi:02d}:{s:02d}.{ms:03d}"

class RollingWriters:
    def __init__(self, outdir, roll_min=5, symlink_current=False, flush_every=1, fsync=False):
        self.outdir = outdir
        self.roll_min = roll_min
        self.symlink_current = symlink_current
        self.flush_every = flush_every
        self.fsync = fsync
        self.current_start = None
        self.csv = None
        self.vtt = None
        self.lines_since_flush = 0

    def _open_files(self, start: datetime):
        self._close()
        self.current_start = start
        d = start.astimezone(timezone.utc)
        day_dir = os.path.join(self.outdir, d.strftime('%Y'), d.strftime('%m'), d.strftime('%d'))
        ensure_dir(day_dir)
        base = d.strftime('%Y%m%d_%H%M')
        csv_path = os.path.join(day_dir, base + '.csv')
        vtt_path = os.path.join(day_dir, base + '.vtt')
        new_csv = not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0
        self.csv = open(csv_path, 'a', newline='', encoding='utf-8')
        if new_csv:
            writer = csv.DictWriter(self.csv, fieldnames=['device_id'] + FIELDS + ['timestamp_utc'])
            writer.writeheader()
        new_vtt = not os.path.exists(vtt_path) or os.path.getsize(vtt_path) == 0
        self.vtt = open(vtt_path, 'a', encoding='utf-8')
        if new_vtt:
            self.vtt.write("WEBVTT\n\n")
        if self.symlink_current:
            try:
                cur_csv = os.path.join(day_dir, 'current.csv')
                cur_vtt = os.path.join(day_dir, 'current.vtt')
                for cur, tgt in [(cur_csv, csv_path),(cur_vtt, vtt_path)]:
                    if os.path.islink(cur) or os.path.exists(cur):
                        try: os.remove(cur)
                        except: pass
                    os.symlink(os.path.basename(tgt), cur)
            except Exception as e:
                print(f"[warn] symlink: {e}", file=sys.stderr)

    def _close(self):
        for f in (self.csv, self.vtt):
            if f:
                try:
                    f.flush()
                    if self.fsync and not f.closed:
                        os.fsync(f.fileno())
                    f.close()
                except: pass
        self.csv = self.vtt = None
        self.lines_since_flush = 0

    def maybe_rotate(self, now_utc: datetime):
        start = floor_to_5min(now_utc, self.roll_min)
        if self.current_start is None or start != self.current_start:
            self._open_files(start)

    def write_row(self, device_id: int, rec: dict, now_utc: datetime):
        writer = csv.DictWriter(self.csv, fieldnames=['device_id'] + FIELDS + ['timestamp_utc'])
        row = {'device_id': device_id}; row.update(rec)
        writer.writerow(row)
        rel_start = now_utc - self.current_start
        rel_end = min(rel_start + timedelta(seconds=1), timedelta(minutes=self.roll_min))
        self.vtt.write(f"{ms_format(rel_start)} --> {ms_format(rel_end)}\n")
        body = (f"{rec.get('timestamp_utc','')} | dev={device_id} | "
                f"lat={rec['latitude']:.6f} | lon={rec['longitude']:.6f} | "
                f"speed={rec['speed']:.3f} | roll={rec['roll']:.3f} | pitch={rec['pitch']:.3f} | "
                f"temp={rec['temperature']:.3f} | hum={int(rec['humidity'])} | "
                f"smoke={int(rec['smoke'])} | tvoc={int(rec['tvoc'])} | "
                f"status={int(rec['status'])} | net={int(rec['net_opt'])} | batt={rec['battery']:.1f} | "
                f"spareA={rec['spareA']:.3f} | spareB={rec['spareB']:.3f} | spareC={rec['spareC']:.3f}\n\n")
        self.vtt.write(body)
        self.lines_since_flush += 1
        if self.lines_since_flush >= self.flush_every:
            try:
                self.csv.flush(); self.vtt.flush()
                if self.fsync:
                    os.fsync(self.csv.fileno()); os.fsync(self.vtt.fileno())
            except Exception as e:
                print(f"[warn] flush: {e}", file=sys.stderr)
            self.lines_since_flush = 0

    def close(self): self._close()

def main():
    ap = argparse.ArgumentParser(description="Blackbox Logger (CSV+VTT, UTC 5-min rolling)")
    ap.add_argument('--port', help='Serial port (auto-detected if not specified)')
    ap.add_argument('--list-ports', action='store_true', help='List available ports and exit')
    ap.add_argument('--auto-port', action='store_true', help='Automatically select best port')
    ap.add_argument('--baud', type=int, default=38400)
    ap.add_argument('--device-id', type=int, default=0)
    ap.add_argument('--interval', type=float, default=1.0)
    ap.add_argument('--timeout', type=float, default=1.5)
    ap.add_argument('--outdir', default='/var/log/blackbox')
    ap.add_argument('--roll-min', type=int, default=5)
    ap.add_argument('--symlink-current', action='store_true')
    ap.add_argument('--flush-every', type=int, default=1)
    ap.add_argument('--fsync', action='store_true')
    args = ap.parse_args()
    
    # 포트 매니저 초기화
    port_manager = SerialPortManager()
    
    # 포트 목록 표시 및 종료
    if args.list_ports:
        port_manager.scan_ports()
        port_manager.print_port_list()
        return
    
    # 포트 선택 로직
    selected_port = None
    
    if args.port:
        # 명시적으로 지정된 포트 사용
        selected_port = args.port
        print(f"지정된 포트 사용: {selected_port}")
    elif args.auto_port:
        # 자동 포트 선택
        selected_port = port_manager.auto_detect_best_port()
        if not selected_port:
            print("오류: 사용 가능한 포트를 찾을 수 없습니다.", file=sys.stderr)
            print("--list-ports 옵션으로 포트 목록을 확인하세요.", file=sys.stderr)
            sys.exit(1)
        print(f"자동 선택된 포트: {selected_port}")
    else:
        # 대화형 포트 선택
        selected_port = port_manager.select_port_interactive()
        if not selected_port:
            print("포트가 선택되지 않았습니다.", file=sys.stderr)
            sys.exit(1)
    
    # 최종 포트 업데이트
    args.port = selected_port

    writers = RollingWriters(args.outdir, args.roll_min, args.symlink_current, args.flush_every, args.fsync)

    with serial.Serial(args.port, baudrate=args.baud, bytesize=serial.EIGHTBITS,
                       parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE) as ser:
        try:
            while True:
                t0 = time.monotonic()
                try:
                    ser.write(build_request(args.device_id)); ser.flush()
                    
                    # STX 동기화
                    if sync_to_stx(ser, args.timeout):
                        # 응답 읽기
                        resp = read_exact(ser, 6, args.timeout)  # type(1) + cmd(1) + dev_id(2) + len(2)
                        if len(resp) == 6:
                            resp_type, resp_cmd, resp_dev_id, resp_len = struct.unpack('<BBHH', resp)
                            if resp_type == TYPE_REQ_SLAVE and resp_cmd == CMD_DATA and resp_len == DATA_LEN:
                                # 데이터 + CRC + ETX 읽기
                                tail = read_exact(ser, DATA_LEN + 3, args.timeout)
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
                                        
                                        # 현재 시간 추가
                                        now_utc = datetime.now(timezone.utc)
                                        row['timestamp_utc'] = now_utc.isoformat()
                                        
                                        # 로그 기록
                                        writers.maybe_rotate(now_utc)
                                        writers.write_row(args.device_id, row, now_utc)
                                        print(f"[{row['year']:04d}-{row['month']:02d}-{row['day']:02d} "
                                              f"{row['hour']:02d}:{row['min']:02d}:{row['sec']:02d}] "
                                              f"lat={row['latitude']:.6f}, lon={row['longitude']:.6f}, "
                                              f"temp={row['temperature']:.1f}°C")
                
                except Exception as e:
                    print(f"[error] {e}", file=sys.stderr)
                
                # 다음 요청까지 대기
                elapsed = time.monotonic() - t0
                sleep_time = max(0, args.interval - elapsed)
                if sleep_time > 0:
                    time.sleep(sleep_time)
                    
        except KeyboardInterrupt:
            print("\n[info] Shutting down...")
        finally:
            writers.close()

if __name__ == "__main__":
    main()