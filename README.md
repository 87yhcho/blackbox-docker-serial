# Blackbox Serial Logger - Docker Version

Docker를 사용한 Blackbox 시리얼 데이터 로깅 시스템입니다.

## 주요 기능

- 🔄 **시리얼 포트 자동 감지**: USB 시리얼 어댑터와 시스템 시리얼 포트를 자동으로 감지하고 선택
- 📊 **실시간 데이터 로깅**: Blackbox 프로토콜을 통한 실시간 데이터 수집
- 📁 **파일 롤링**: 5분 단위로 CSV 및 VTT 파일 자동 생성
- 🐳 **Docker 컨테이너**: 격리된 환경에서 안정적인 실행
- 🔧 **자동 재시작**: 오류 발생 시 자동 재시작

## 시스템 요구사항

- Docker 및 Docker Compose
- Ubuntu 24.04 LTS (권장)
- 시리얼 포트 접근 권한

## 사용법

### 1. 컨테이너 실행 (자동 포트 선택)
```bash
docker compose up -d
```

### 2. 수동 포트 지정
```bash
# docker-compose.yml에서 --auto-port를 --port /dev/ttyUSB0 으로 변경 후
docker compose up -d --build
```

### 3. 포트 목록 확인
```bash
python3 logger.py --list-ports
```

### 4. 로그 확인
```bash
docker logs blackbox-logger -f
```

## 설정

### docker-compose.yml
- `--auto-port`: 자동 포트 선택 (USB 시리얼 우선)
- `--device-id 3`: 블랙박스 디바이스 ID
- `--interval 1.0`: 요청 간격 (초)
- `--timeout 1.5`: 응답 대기 시간 (초)
- `--roll-min 5`: 파일 롤링 주기 (분)

### 시리얼 포트 우선순위
1. **USB 시리얼 포트** (예: /dev/ttyUSB0, /dev/ttyACM0)
2. **시스템 시리얼 포트** (예: /dev/ttyS0)
3. **기타 포트**

## 데이터 출력

로그 데이터는 `./data` 디렉토리에 다음 형식으로 저장됩니다:

```
data/
├── 2024/
│   └── 08/
│       └── 05/
│           ├── 20240805_1430.csv  # CSV 데이터
│           ├── 20240805_1430.vtt  # WebVTT 자막
│           ├── current.csv         # 현재 파일 심볼릭 링크
│           └── current.vtt
```

## 프로토콜

Blackbox 시리얼 프로토콜:
- **보레이트**: 38400 bps
- **프레임 포맷**: 8N1 (8 data bits, No parity, 1 stop bit)
- **CRC**: CRC-16/MODBUS
- **타임존**: UTC

## 문제 해결

### 포트 권한 오류
```bash
sudo chmod a+rw /dev/ttyUSB0
# 또는
sudo usermod -a -G dialout $USER
```

### 컨테이너 재시작
```bash
docker compose restart
```

### 로그 확인
```bash
docker logs blackbox-logger --tail 50
```

## 개발

### 로컬 테스트
```bash
python3 logger.py --list-ports
python3 logger.py --auto-port --outdir ./test_data
```

### 이미지 재빌드
```bash
docker compose up --build -d
```