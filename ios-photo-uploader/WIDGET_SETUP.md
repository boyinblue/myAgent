# 홈 화면 위젯 (가상 사무실 · 추천 사진) 설정

아이폰 홈 화면에 **가상 사무실**(Small/Medium)과 **추천 사진**(Small/Medium) 위젯을 추가하기 위한 코드와 타깃 설정 안내입니다.
위젯 코드는 `MyAgentPhotosWidget/`, 앱·위젯 공용 코드는 `Shared/` 에 들어 있습니다.

> 이 저장소는 XcodeGen(`project.yml`)으로 `.xcodeproj` 를 만듭니다. `project.yml` 에 이미 `MyAgentPhotosWidget` 타깃이 들어 있어
> `ios-photo-uploader/**` 를 푸시하면 GitHub Actions 의 **iOS 사진 앱 빌드** 가 앱과 위젯(`MyAgentPhotosWidget.appex`)을 함께 빌드합니다.
> 아래 **5단계**는 Mac 에서 Xcode 로 직접 타깃을 만들 때 참고용입니다.

## 파일 구성

| 파일 | 들어가는 타깃 | 역할 |
|---|---|---|
| `Shared/WidgetDataStore.swift` | 앱 + 위젯 | App Group(`group.com.myagent.photos`) 공유 저장소, 스냅샷·설정·세션 쿠키·썸네일 파일, App Group 진단(`WidgetShared.diagnoseAppGroup()`) |
| `Shared/WidgetDataRefresher.swift` | 앱 + 위젯 | 집 LAN → 외부 ngrok 자동 전환, `/api/office`·`/api/photos?sort=weight&per_page=12`·썸네일 다운로드 (App Group 이 없으면 썸네일을 메모리 `Outcome.photoImages` 로도 돌려줌) |
| `Shared/WidgetConfigIntent.swift` | 앱 + 위젯 | 위젯 편집(`AppIntent`) 설정 `MyAgentWidgetConfigIntent` — 집 LAN 주소·외부 주소·기기 토큰·대시보드 토큰·셀룰러 허용, `WidgetConfigResolver` |
| `MyAgentPhotos/WidgetBridge.swift` | 앱 | 앱 설정을 App Group 에 넘기고, 갱신 후 `WidgetCenter.reloadAllTimelines()` |
| `MyAgentPhotos/SettingsView.swift` | 앱 | 집 LAN 주소·외부 ngrok 주소·대시보드 접속 토큰 입력, “위젯 데이터 지금 새로고침” 버튼 |
| `MyAgentPhotosWidget/MyAgentPhotosWidgetBundle.swift` | 위젯 | `@main WidgetBundle` — OfficeWidget + PhotoWidget |
| `MyAgentPhotosWidget/OfficeWidget.swift` | 위젯 | **가상 사무실** 위젯 (Small / Medium) |
| `MyAgentPhotosWidget/PhotoWidget.swift` | 위젯 | **추천 사진** 위젯 (Small / Medium) |
| `MyAgentPhotos/MyAgentPhotos.entitlements` | 앱 | App Group `group.com.myagent.photos` |
| `MyAgentPhotosWidget/MyAgentPhotosWidget.entitlements` | 위젯 | App Group `group.com.myagent.photos` |

## 동작 요약

1. **메인 앱**이 설정(집 LAN 주소, 외부 ngrok 주소, 기기 토큰, 대시보드 접속 토큰)을 App Group `WidgetData/config.json` 에 씁니다.
   앱을 열 때·업로드가 끝났을 때·설정의 “위젯 데이터 지금 새로고침”을 누를 때 `WidgetDataStore`(사무실 `office.json`, 추천 사진 `photos.json`, 썸네일 `Photos/photo-<id>.jpg`)를 갱신하고 위젯을 다시 그립니다.
2. **위젯 TimelineProvider** 는 15분(사무실) / 30분(사진) 마다 스스로 갱신합니다. 네트워크가 없거나 실패하면 App Group 에 마지막으로 저장된 스냅샷을 “마지막 갱신 HH:mm” 표시와 함께 보여 줍니다.
   - 두 위젯 모두 `AppIntentConfiguration` + `MyAgentWidgetConfigIntent` 로, **위젯 편집**(홈 화면 위젯 길게 누르기 › 위젯 편집)에 주소·토큰을 직접 넣을 수 있습니다. 비어 있지 않은 값이 App Group 설정보다 먼저 쓰이고, 빈 항목은 App Group 설정에서 채웁니다.
   - App Group 이 `nil` 이어도(Sideloadly + 무료 Apple ID 등) 위젯 편집에서 입력한 값으로 직접 서버를 읽어 표시하고, 추천 사진 썸네일은 메모리(`PhotoEntry.images`)로 바로 그립니다.
   - 앱 설정의 “위젯 데이터 지금 새로고침” 바로 아래에 **`App Group: 연결됨 (<이름>)` / `App Group: 없음 (Sideloadly 무료 계정 등) — …위젯 편집에서 주소·토큰을 직접 입력해 주세요.`** 진단 줄이 표시됩니다.
3. **주소 선택** — 집 LAN 주소로 `/api/phone/ping` 을 2.5초 안에 확인하고, 응답이 없으면 외부(ngrok) 주소로 자동 전환합니다.
   - 외부 주소에는 `ngrok-skip-browser-warning: 1` 헤더를 붙입니다.
   - 인증 없는 요청은 보내지 않습니다. 항상 `Authorization: Bearer <PHONE_UPLOAD_TOKEN>` 을 함께 보냅니다.
   - `/api/office`·`/api/photos` 는 집 LAN 에서는 로컬 모드(`DASHBOARD_LOCAL_MODE=1`, Apache 경유)로 통과하고, 집 밖(ngrok)에서는 설정의 **대시보드 접속 토큰**(텔레그램 링크의 `?token=` 값)으로 받은 세션 쿠키(`Cookie: session=…`)로 읽습니다. 이 값은 선택 사항이며, 비워 두면 위젯은 집 와이파이에서만 새 데이터를 받고 밖에서는 캐시를 보여 줍니다.
4. **민감 사진 제외** — 서버 `/api/photos` 가 기본으로 민감 사진을 빼고, 응답에 `sensitive: true` 가 있으면 클라이언트에서도 한 번 더 거릅니다.
5. 추천 사진은 `sort=weight` 상위 12장 풀에서 6시간마다 다른 3장(그중 Small 은 1장)을 골라 보여 줍니다. 대표 문구는 사진 요약의 `label.text`(메모 → 폴더 → 태그 순)를 씁니다. 서버 `/api/photos` 는 장수 인자를 `per_page` 로 받습니다(최대 200) — `limit` 이 아닙니다.

## Xcode 에 위젯 타깃 추가하기 (5단계)

Mac 에서 이 저장소를 연 다음 순서대로 하면 됩니다.

1. **프로젝트 열기** — `cd ios-photo-uploader && xcodegen generate && open MyAgentPhotos.xcodeproj`
   (또는 Xcode 에서 `MyAgentPhotos.xcodeproj` 를 엽니다.) 그다음 메뉴 **File › New › Target…** 에서 **iOS › Widget Extension** 을 고릅니다.
   Product Name 은 `MyAgentPhotosWidget`, **Include Configuration App Intent** 는 끔 상태(StaticConfiguration 사용)로 두고, Team 은 본인 Apple ID 팀을 고른 뒤 **Finish**.
2. **번들 ID·배포 버전 확인** — 새 위젯 타깃의 **General** 탭에서 Deployment Target 을 **iOS 17.0** 으로 맞추고,
   Bundle Identifier 를 `com.myagent.photos.widget` 로 바꿉니다. (메인 앱 `com.myagent.photos` 의 하위 번들 ID 여야 합니다.)
   Display Name 은 `myAgent 위젯` 정도로 둡니다.
3. **파일 넣기** — Xcode 가 만들어 준 위젯 템플릿 Swift 파일(`MyAgentPhotosWidget.swift` 등)을 삭제하고,
   이 저장소의 `MyAgentPhotosWidget/MyAgentPhotosWidgetBundle.swift`, `OfficeWidget.swift`, `PhotoWidget.swift` 를 위젯 타깃에 추가합니다.
   같은 방법으로 `Shared/WidgetDataStore.swift`, `Shared/WidgetDataRefresher.swift` 를 추가하고 **Target Membership** 에서
   `MyAgentPhotos`(앱)와 `MyAgentPhotosWidget`(위젯)을 **둘 다** 체크합니다.
4. **App Groups 권한** — 메인 앱 타깃과 위젯 타깃 모두 **Signing & Capabilities › + Capability › App Groups** 로 `group.com.myagent.photos` 를 추가합니다.
   (이미 만들어 둔 `MyAgentPhotos/MyAgentPhotos.entitlements`, `MyAgentPhotosWidget/MyAgentPhotosWidget.entitlements` 를 각 타깃의
   **Build Settings › Code Signing Entitlements** 에 지정해도 됩니다.)
5. **임베드 확인·빌드** — 메인 앱 타깃 **General › Frameworks, Libraries, and Embedded Content**(또는 Build Phases 의 Embed Foundation Extensions)에
   `MyAgentPhotosWidget.appex` 가 **Embed & Sign** 으로 들어 있는지 확인하고 **⌘B** 빌드.
   아이폰에서 실행한 뒤 홈 화면을 길게 눌러 **+** › `myAgent 위젯` › 가상 사무실/추천 사진 위젯을 추가합니다.

## XcodeGen(`project.yml`)으로 한 번에 켜기 (CI 빌드 포함)

Xcode 없이 GitHub Actions 로 빌드하는 이 저장소에서는 `project.yml` 에 아래를 붙이면 `xcodegen generate` 때 위젯 타깃과
앱의 임베드 설정이 자동으로 만들어집니다. (붙인 뒤 `ios-photo-uploader/**` 를 푸시하면 iOS 빌드 워크플로가 앱+위젯을 함께 빌드합니다.)

```yaml
targets:
  MyAgentPhotos:
    sources: [MyAgentPhotos, Shared]
    dependencies:
      # ... 기존 패키지 의존성 유지 ...
      - target: MyAgentPhotosWidget
        embed: true
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.myagent.photos
        CODE_SIGN_ENTITLEMENTS: MyAgentPhotos/MyAgentPhotos.entitlements
        # ... 기존 설정 유지 ...

  MyAgentPhotosWidget:
    type: app-extension
    platform: iOS
    sources: [MyAgentPhotosWidget, Shared]
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.myagent.photos.widget
        TARGETED_DEVICE_FAMILY: "1"
        GENERATE_INFOPLIST_FILE: NO
        APPLICATION_EXTENSION_API_ONLY: YES
        CODE_SIGN_ENTITLEMENTS: MyAgentPhotosWidget/MyAgentPhotosWidget.entitlements
        SKIP_INSTALL: YES
    info:
      path: MyAgentPhotosWidget/Info.plist
      properties:
        CFBundleDisplayName: myAgent 위젯
        CFBundleShortVersionString: $(MARKETING_VERSION)
        CFBundleVersion: $(CURRENT_PROJECT_VERSION)
        NSExtension:
          NSExtensionPointIdentifier: com.apple.widgetkit-extension
```

> ⚠️ 위 `MyAgentPhotos` 항목은 기존 `project.yml` 의 같은 타깃에 합쳐야 합니다(같은 키를 두 번 쓰면 안 됨).
> `embed: true` 로 앱에 `.appex` 가 PlugIns 폴더로 들어갑니다.

## 무료 Apple ID · Sideloadly 주의

- 위젯 확장은 **별도의 App ID**(`com.myagent.photos.widget`)와 **App Group** 을 씁니다.
  무료 Apple ID 는 7일마다 App ID 가 만료되고 한 번에 10개까지만 만들 수 있어, 위젯을 넣으면 App ID 를 하나 더 씁니다.
- App Group 이름(`group.com.myagent.photos`)은 Apple 전체에서 유일해야 합니다. 무료 계정 서명 도구는 이름을 팀 ID 를 붙여 다시 등록하고
  Info.plist 의 `ALTAppGroups` 에 적어 두기도 합니다. 이 앱은 `Bundle.main` 의 `ALTAppGroups` 를 **먼저** 읽고, 없으면
  `group.com.myagent.photos` 를 씁니다. 앱 설정에서 **`App Group: 연결됨 / 없음`** 진단 줄로 실제 상태를 바로 확인하세요.
- **App Group 이 “없음”이면** 홈 화면 위젯을 길게 눌러 **위젯 편집**에서 집 LAN 주소(또는 외부 주소)·기기 토큰·(필요하면) 대시보드 접속 토큰을 직접 입력합니다.
  위젯이 15분/30분마다 그 값으로 서버를 직접 읽어 바로 표시합니다(App Group 없이도 동작).
- Sideloadly 의 **Advanced Options › Remove App Extensions** 는 **체크 해제** 상태로 설치해야 위젯이 들어갑니다(체크하면 위젯이 빠집니다).
- 유료 Apple Developer 계정이면 App Groups 가 바로 동작합니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| 위젯이 “설정 없음 · 위젯 편집에서 입력하거나 앱에서 새로고침” | 앱 설정의 **App Group 진단 줄**을 봅니다. `연결됨`이면 앱 설정에서 주소·토큰을 넣고 **위젯 데이터 지금 새로고침**을 누릅니다. `없음`이면 홈 화면 위젯을 길게 눌러 **위젯 편집**에서 주소·토큰을 직접 입력합니다 |
| 위젯 편집에 값을 넣었는데도 안 됨 | 집 LAN 이면 위젯과 같은 와이파이인지, 토큰이 `.env` 의 `PHONE_UPLOAD_TOKEN` 과 같은지 확인. 집 밖이면 외부 주소와 **대시보드 접속 토큰**도 함께 넣습니다 |
| 사무실·추천 사진이 “권한 없음” | 집 LAN 밖이면 설정의 **대시보드 접속 토큰**(텔레그램 링크의 `?token=`)을 넣습니다. 집 LAN 에서도 안 되면 서버 `.env` 의 `DASHBOARD_LOCAL_MODE=1` 과 Apache HTTPS 경로 확인 |
| 추천 사진이 안 보임 | 서버 사진 SSD 가 연결돼 있는지(썸네일 404) 확인. 서버 사진 인덱스에 사진이 있어야 합니다 |
| 사진이 예전 것 그대로 | 위젯은 30분마다, 앱은 열 때·업로드 뒤 갱신합니다. 설정의 새로고침 버튼으로 바로 갱신할 수 있습니다 |
| “마지막 갱신” 이 계속 표시 | 최근 갱신이 실패해 캐시를 보여 주는 중입니다. 메인 앱 설정의 **연결 확인** 으로 집 Wi-Fi / 외부 ngrok 중 어디로 연결되는지 확인합니다 |
