"""
시리얼 포트 관리 모듈 - blackbox-logger용
"""

import serial
import serial.tools.list_ports
import logging
import os
import re
from typing import List, Dict, Optional, NamedTuple

# 로깅 설정
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class PortInfo(NamedTuple):
    """시리얼 포트 정보"""
    device: str
    name: str
    description: str
    hwid: str
    vid: Optional[int]
    pid: Optional[int]
    serial_number: Optional[str]
    location: Optional[str]
    manufacturer: Optional[str]
    product: Optional[str]
    interface: Optional[str]
    port_type: str  # 'system', 'usb', 'bluetooth', 'unknown'


class SerialPortManager:
    """시리얼 포트를 관리하는 클래스"""
    
    def __init__(self):
        """포트 관리자 초기화"""
        self.available_ports = []
        self.port_details = {}
        logger.info("SerialPortManager 초기화")
    
    def scan_ports(self) -> List[Dict]:
        """
        사용 가능한 시리얼 포트 자동 스캔
        
        Returns:
            List[Dict]: 포트 정보가 포함된 딕셔너리 목록
        """
        available_ports = []
        self.port_details = {}
        
        # pyserial의 list_ports를 사용하여 시스템의 모든 시리얼 포트 스캔
        ports = serial.tools.list_ports.comports()
        
        for port in ports:
            port_info = self._analyze_port(port)
            port_dict = {
                'device': port_info.device,
                'name': port_info.name,
                'description': port_info.description,
                'type': port_info.port_type,
                'hwid': port_info.hwid,
                'vid': port_info.vid,
                'pid': port_info.pid,
                'serial_number': port_info.serial_number,
                'manufacturer': port_info.manufacturer,
                'product': port_info.product,
                'location': port_info.location,
                'interface': port_info.interface,
                'available': self._test_port_access(port_info.device)
            }
            
            available_ports.append(port_dict)
            self.port_details[port_info.device] = port_info
            
            logger.debug(f"포트 발견: {port_info.device} ({port_info.port_type}) - {port_info.description}")
        
        # 포트 타입별로 정렬 (시스템 포트 먼저, 그 다음 USB)
        available_ports.sort(key=lambda x: (
            0 if x['type'] == 'system' else 1 if x['type'] == 'usb' else 2,
            x['device']
        ))
        
        self.available_ports = available_ports
        logger.info(f"포트 스캔 완료: {len(available_ports)}개 포트 발견")
        return available_ports
    
    def _analyze_port(self, port) -> PortInfo:
        """
        포트 정보를 분석하여 타입을 결정
        
        Args:
            port: ListPortInfo 객체
            
        Returns:
            PortInfo: 분석된 포트 정보
        """
        device = port.device
        description = port.description or "Unknown"
        hwid = port.hwid or ""
        
        # 포트 타입 결정
        port_type = "unknown"
        
        # Linux/Unix 시스템에서 포트 타입 분류
        if device.startswith('/dev/'):
            if re.match(r'/dev/ttyS\d+', device):
                port_type = "system"  # 내장 시리얼 포트
            elif re.match(r'/dev/ttyUSB\d+', device):
                port_type = "usb"     # USB-to-Serial 어댑터
            elif re.match(r'/dev/ttyACM\d+', device):
                port_type = "usb"     # USB CDC ACM 디바이스
            elif re.match(r'/dev/rfcomm\d+', device):
                port_type = "bluetooth"
        # Windows 시스템
        elif device.startswith('COM'):
            if "USB" in hwid.upper() or "VID_" in hwid.upper():
                port_type = "usb"
            else:
                port_type = "system"
        
        # VID/PID 추출
        vid = None
        pid = None
        if hwid:
            vid_match = re.search(r'VID_([0-9A-F]{4})', hwid.upper())
            pid_match = re.search(r'PID_([0-9A-F]{4})', hwid.upper())
            if vid_match:
                vid = int(vid_match.group(1), 16)
            if pid_match:
                pid = int(pid_match.group(1), 16)
        
        return PortInfo(
            device=device,
            name=port.name or device,
            description=description,
            hwid=hwid,
            vid=vid,
            pid=pid,
            serial_number=port.serial_number,
            location=port.location,
            manufacturer=port.manufacturer,
            product=port.product,
            interface=port.interface,
            port_type=port_type
        )
    
    def _test_port_access(self, port_device: str) -> bool:
        """
        포트 접근 가능성 테스트
        
        Args:
            port_device: 포트 디바이스 경로
            
        Returns:
            bool: 접근 가능 여부
        """
        try:
            # 짧은 타임아웃으로 연결 테스트
            test_connection = serial.Serial()
            test_connection.port = port_device
            test_connection.timeout = 0.1
            test_connection.open()
            test_connection.close()
            return True
        except (serial.SerialException, OSError, PermissionError) as e:
            logger.debug(f"포트 {port_device} 접근 테스트 실패: {e}")
            return False
    
    def get_ports_by_type(self, port_type: str = None) -> List[Dict]:
        """
        타입별 포트 목록 반환
        
        Args:
            port_type: 포트 타입 ('system', 'usb', 'bluetooth', None=전체)
            
        Returns:
            List[Dict]: 필터링된 포트 목록
        """
        if port_type is None:
            return self.available_ports
        
        return [port for port in self.available_ports if port['type'] == port_type]
    
    def get_system_serial_ports(self) -> List[Dict]:
        """시스템 내장 시리얼 포트 목록 반환"""
        return self.get_ports_by_type('system')
    
    def get_usb_serial_ports(self) -> List[Dict]:
        """USB 시리얼 포트 목록 반환"""
        return self.get_ports_by_type('usb')
    
    def auto_detect_best_port(self) -> Optional[str]:
        """
        가장 적합한 포트 자동 선택
        우선순위: 사용 가능한 USB 시리얼 > 시스템 시리얼
        
        Returns:
            Optional[str]: 선택된 포트 또는 None
        """
        self.scan_ports()
        
        # 사용 가능한 포트들만 필터링
        available_ports = [p for p in self.available_ports if p['available']]
        
        if not available_ports:
            logger.warning("사용 가능한 포트가 없습니다.")
            return None
        
        # USB 시리얼 포트 우선
        usb_ports = [p for p in available_ports if p['type'] == 'usb']
        if usb_ports:
            selected = usb_ports[0]['device']
            logger.info(f"USB 시리얼 포트 자동 선택: {selected}")
            return selected
        
        # 시스템 시리얼 포트
        system_ports = [p for p in available_ports if p['type'] == 'system']
        if system_ports:
            selected = system_ports[0]['device']
            logger.info(f"시스템 시리얼 포트 자동 선택: {selected}")
            return selected
        
        # 기타 포트
        if available_ports:
            selected = available_ports[0]['device']
            logger.info(f"기타 포트 자동 선택: {selected}")
            return selected
        
        return None
    
    def print_port_list(self):
        """
        사용 가능한 포트 목록을 보기 좋게 출력
        """
        if not self.available_ports:
            print("발견된 포트가 없습니다.")
            return
        
        print("\n=== 시리얼 포트 목록 ===")
        
        # 타입별로 그룹화하여 출력
        types = {}
        for port in self.available_ports:
            port_type = port['type']
            if port_type not in types:
                types[port_type] = []
            types[port_type].append(port)
        
        type_names = {
            'system': '시스템 시리얼 포트',
            'usb': 'USB 시리얼 포트',
            'bluetooth': '블루투스 포트',
            'unknown': '기타 포트'
        }
        
        for port_type, ports in types.items():
            print(f"\n--- {type_names.get(port_type, port_type.upper())} ---")
            for port in ports:
                status = "✅ 사용 가능" if port['available'] else "❌ 사용 불가"
                extra_info = []
                if port['manufacturer']:
                    extra_info.append(f"제조사: {port['manufacturer']}")
                if port['product']:
                    extra_info.append(f"제품: {port['product']}")
                elif port['description'] != 'Unknown':
                    extra_info.append(f"설명: {port['description']}")
                if port['vid'] and port['pid']:
                    extra_info.append(f"VID:PID: {port['vid']:04X}:{port['pid']:04X}")
                
                extra_text = f" ({', '.join(extra_info)})" if extra_info else ""
                print(f"  {port['device']}{extra_text} - {status}")
        
        print()
    
    def select_port_interactive(self) -> Optional[str]:
        """
        대화형 포트 선택
        
        Returns:
            Optional[str]: 선택된 포트 또는 None
        """
        self.scan_ports()
        
        if not self.available_ports:
            print("사용 가능한 포트가 없습니다.")
            return None
        
        # 사용 가능한 포트들만 필터링
        available_ports = [p for p in self.available_ports if p['available']]
        
        if not available_ports:
            print("사용 가능한 포트가 없습니다.")
            self.print_port_list()
            return None
        
        self.print_port_list()
        
        print("사용 가능한 포트:")
        for i, port in enumerate(available_ports, 1):
            type_icon = {'system': '🔌', 'usb': '🔗', 'bluetooth': '📱', 'unknown': '❓'}.get(port['type'], '❓')
            print(f"  {i}: {type_icon} {port['device']} - {port['description']}")
        
        # 기본값으로 첫 번째 사용 가능한 포트 제안
        default_port = available_ports[0]['device']
        
        try:
            while True:
                response = input(f"\n포트를 선택하세요 (1-{len(available_ports)}, Enter: {default_port}): ").strip()
                
                if not response:
                    print(f"기본값 선택: {default_port}")
                    return default_port
                
                try:
                    choice = int(response)
                    if 1 <= choice <= len(available_ports):
                        selected_port = available_ports[choice - 1]['device']
                        print(f"선택된 포트: {selected_port}")
                        return selected_port
                    else:
                        print(f"올바른 번호를 입력하세요 (1-{len(available_ports)})")
                except ValueError:
                    print("숫자를 입력하세요.")
        
        except KeyboardInterrupt:
            print("\n포트 선택이 취소되었습니다.")
            return None