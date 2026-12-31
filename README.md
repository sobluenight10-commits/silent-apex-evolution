# Silent Apex 자기진화 시스템 v1.1

이 시스템은 단순 매출 보고봇이 아닙니다. **상품 코드·평가 가중치·생성 프롬프트를 버전별로 바꾸고, 측정 결과가 나쁘면 이전 규칙으로 롤백하는 통제된 자기진화 루프**입니다.

## 진화 순서

1. **Sense:** Apify 공개 Store에서 수요 프록시를 읽고, 추적 상품(SponsorScan)과 기존 실험의 유료 사용자·Profit·Cost·실행 수를 읽습니다.
2. **Mutate:** LLM이 시장·실패 기록·현재 포트폴리오를 바탕으로 새 상품 변형을 제안합니다. 선택 가중치와 생성 프롬프트도 함께 변이할 수 있습니다.
3. **Verify (offline):**
   - AST로 금지 import·`os.environ`·파일·subprocess·eval 등을 차단
   - 도메인 allowlist와 가격 범위 검증
   - 후보 코드에 Secret을 넘기지 않고 fixture 네트워크만 사용해 단위 테스트
4. **Verify (private canary):** 테스트가 통과한 후보만 비공개 Apify Actor로 빌드하고 실제 클라우드 smoke input으로 실행합니다.
5. **Promote:** 품질 점수와 canary를 통과하면 PPE(`pay per event`)와 `isPublic`을 공식 API로 설정해 공개합니다. Store 검색 등재는 Apify의 별도 Listing 검사를 따릅니다. **주간 목표는 실제 공개까지 끝낸 서로 다른 제품 2개**이며, 후보 생성·오프라인 검증·비공개 canary는 목표 실적으로 세지 않습니다.
6. **Backfill:** 하루 두 번 실행하면서 주간 공개 수가 2개에 못 미치면 새 후보를 최대 4회까지 검토합니다. 한 번의 실행에서 공개하는 제품은 최대 2개로 제한합니다. 중복·불합격 후보를 억지로 공개해 주간 숫자를 채우지 않습니다. 제목·가격·주석만 바꾼 복제품도 코드 행위 지문으로 걸러냅니다.
7. **Learn / rollback:** 정책 가중치와 프롬프트의 성과를 버전별로 기록하고, 설정 주기 동안 기존 baseline보다 성과가 나쁘면 이전 최고 genome으로 롤백합니다.
8. **Cull:** 자동 공개한 실험이 21일 지나도록 유료 사용자가 0이면 `isDeprecated` 처리합니다. 유료 사용자 수를 모르는 `null`은 0으로 바꾸지 않으므로 폐기하지 않습니다. 핵심 추적 상품 `SponsorScan`은 자동 폐기 대상에서 제외합니다.

## 완전 자동화의 정확한 의미

부트스트랩이 끝난 뒤에는 **주 2개 공개 목표를 향한 아이디어 생성, 코드 작성, 테스트, 부족분 보충, 배포, 가격 설정, 공개, 폐기, 전략 롤백, 상태 보고**가 사람 없이 실행됩니다. 목표 미달은 `backfill_required`로 그대로 기록하며, 품질이 낮은 제품을 공개해 목표를 달성한 것처럼 꾸미지 않습니다.

단, 다음은 플랫폼 외부 사실이라 자동으로 해결할 수 없습니다.

- KYC 심사 지연·반려
- Apify Store 등재 검사 기간과 거부
- 90일이 지난 API 토큰 교체
- LLM 공급자의 계정 잔액·요금 정책
- 새 상품에 실제 구매자가 생기는 것 — 코드 자동 공개는 매출 보증이 아님

## 비용과 한도

- 주간 집계는 매주 월요일 00:00 UTC에 초기화하며, 기본 목표는 공개 제품 2개입니다.
- 하루 2회(05:00·17:00 UTC) 실행합니다. 목표가 남아 있으면 실행당 최대 4개 후보를 검토하고 최대 2개 제품을 공개합니다. 목표를 채우면 그 주의 추가 후보 생성과 LLM 호출을 멈춥니다.
- LLM 호출은 `max_tokens=6000`으로 제한합니다. 다만 **실제 달러 비용 상한은 LLM 공급자의 가격과 계정 한도에 따라 달라지므로 공급자 대시보드의 예산 한도를 함께 켜는 것이 안전**합니다.
- canary 실행은 `memory=512MB`, 짧은 timeout과 `maxTotalChargeUsd`를 사용하지만 **플랫폼 컴퓨팅 비용은 별도로 Apify 사용량에서 나갈 수 있습니다.** 테스트 비용이 무료라고 주장하지 않습니다.
- 공개 실험 수는 기본 최대 12개입니다.

## 보고

`public/latest-report.json`에는 다음만 기록합니다.

- 주간 `generated·validated·canary_passed·published·rejected·deprecated·duplicates_skipped·attempts` 집계와 목표 달성 여부
- 추적 상품과 실험의 Profit·Cost·유료 사용자 수(모르는 값은 `null`)
- 품질 점수, canary 통과 여부, 공개 승격 여부
- 진행된 policy mutation과 rollback
- 이번 주기에 폐기된 실험
- 경고와 `data_complete` 여부

토큰·이메일·주소·VAT 번호·신분 정보는 보고서에 쓰지 않습니다.

## 긴급 킬 스위치

- **즉시 전체 진화 정지:** repo 루트에 이름이 정확히 `STOP`인 파일을 만듭니다. 다음 실행부터 LLM 호출·배포·자동 폐기가 모두 멈춥니다.
- **신규 공개만 중지:** `evolution/genome.json`에서 `"auto_publish": false`로 바꿉니다. 후보는 계속 비공개 canary로만 검증됩니다.
- **스케줄만 중지:** GitHub `Actions → Silent Apex self-evolution` 메뉴에서 workflow를 Disable 합니다.
