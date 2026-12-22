# realiz-data

RealiZ 앱이 읽는 **시장 데이터 스냅샷**을 매일 만드는 저장소입니다.

- GitHub Actions가 매일 한국시간 06:17쯤 국토부 아파트 매매·전월세 실거래를 받아 `data` 브랜치에 올립니다.
- 앱은 국토부를 직접 부르지 않고 이 파일만 내려받습니다. 사용자가 늘어도 국토부 호출은 하루 수십~수백 회로 고정됩니다.
- 올라가는 것은 공공데이터(국토교통부 실거래가)를 월별로 묶은 파일뿐이며, 인증키는 저장소에 들어 있지 않습니다.

데이터 출처: 국토교통부 아파트 매매·전월세 실거래가 (공공데이터포털)

## 설정 (한 번만)

1. 이 저장소를 **Public**으로 만든다.
2. `Settings` → `Secrets and variables` → `Actions` → `New repository secret`
   - Name: `MOLIT_KEY`
   - Secret: 공공데이터포털 인증키(국토부 아파트 매매 API와 같은 키)
3. `Settings` → `Actions` → `General` → `Workflow permissions` 에서 **Read and write permissions** 선택 후 저장
4. `Actions` 탭 → `snapshot` → `Run workflow` 로 처음 한 번 직접 실행 (5~10분)
5. 성공하면 `data` 브랜치가 생기고 `manifest.json` 이 보입니다.
   앱의 `HomeViewModel.SNAPSHOT_BASE_URL` 에 아래 주소를 넣습니다.

       https://raw.githubusercontent.com/<계정>/<저장소>/data

## 운영 메모

- 실패하면 GitHub에서 메일이 옵니다. 앱은 직전에 받아 둔 데이터를 계속 보여줍니다.
- 60일 동안 저장소에 활동이 없으면 GitHub이 예약 실행을 끌 수 있습니다. 메일이 오면 `Actions` 탭에서 다시 켜세요.
- 지역을 바꾸려면 `scripts/build_snapshot.py` 의 `DISTRICTS` 와 앱 `AptTradeRepository.targetSggCodes` 를 **같이** 바꿉니다.
- 로컬 테스트: `MOLIT_KEY=키 python3 scripts/build_snapshot.py --out out`
