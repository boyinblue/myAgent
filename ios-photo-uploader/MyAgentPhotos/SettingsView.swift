import SwiftUI

/// 설정 첫 화면: 전송 상태 · 연결 · 자주 쓰는 스위치. 자세한 항목은 하위 화면에 둡니다.
struct SettingsView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @Environment(\.dismiss) private var dismiss
    @State private var showQRScanner = false
    @ObservedObject private var session = AppSession.shared
    @State private var confirmLogout = false

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    NavigationLink {
                        TransferView()
                    } label: {
                        LabeledContent {
                            if uploader.lastError != nil {
                                Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.orange)
                                    .accessibilityLabel("오류 있음")
                            } else {
                                Text("\(uploader.pendingCount)").monospacedDigit()
                            }
                        } label: {
                            Label("전송", systemImage: "arrow.up.circle")
                        }
                    }
                }

                Section {
                    Button { showQRScanner = true } label: {
                        Label("QR 연결", systemImage: "qrcode.viewfinder")
                    }
                    NavigationLink { ServerSettingsView() } label: {
                        Label("서버", systemImage: "server.rack")
                    }
                }

                Section {
                    Toggle(isOn: $settings.allowCellular) {
                        Label("데이터로 전송", systemImage: "antenna.radiowaves.left.and.right")
                    }
                    .onChange(of: settings.allowCellular) {
                        Task { await Uploader.shared.cellularSettingChanged() }
                    }
                    Toggle(isOn: $settings.includeVideos) {
                        Label("동영상 전송", systemImage: "video")
                    }
                    Toggle(isOn: $settings.keepScreenOn) {
                        Label("전송 중 화면 켜기", systemImage: "sun.max")
                    }
                    .onChange(of: settings.keepScreenOn) { _, _ in uploader.refreshIdleTimer() }
                    Toggle(isOn: $settings.voiceAutoPause) {
                        Label("무음이면 녹음 멈춤", systemImage: "waveform")
                    }
                    .disabled(VoiceRecorder.shared.isRecording)
                }

                Section {
                    NavigationLink { MaintenanceSettingsView() } label: {
                        Label("고급", systemImage: "wrench.and.screwdriver")
                    }
                }

                Section {
                    LabeledContent {
                        Text(session.user?.name ?? "")
                    } label: {
                        Label("계정", systemImage: "person.crop.circle")
                    }
                    Button("로그아웃", role: .destructive) { confirmLogout = true }
                        .confirmationDialog("로그아웃할까요?", isPresented: $confirmLogout, titleVisibility: .visible) {
                            Button("로그아웃", role: .destructive) { Task { await session.logout() } }
                        } message: {
                            Text("사진 전송은 계속됩니다.")
                        }
                }

                Section {
                    NavigationLink { AppInfoView() } label: {
                        HStack {
                            Label("정보", systemImage: "info.circle")
                            Spacer(minLength: 8)
                            Text(AppVersion.display)
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                                .monospacedDigit()
                        }
                    }
                }
            }
            .navigationTitle("설정")
            .navigationBarTitleDisplayMode(.inline)
            .sheet(isPresented: $showQRScanner) {
                QRCodePairingSheet()
                    .environmentObject(settings)
            }
            .toolbar {
                Button("완료") {
                    dismiss()
                    Task { await uploader.sync(reason: "설정 변경") }
                }
            }
        }
    }
}

/// 설정 › 서버: 전송 방식과 주소·토큰
struct ServerSettingsView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @State private var pingResult = ""
    @State private var pinging = false

    var body: some View {
        Form {
            Section {
                Picker("전송 방식", selection: $settings.transport) {
                    ForEach(TransportKind.allCases) { Text($0.label).tag($0) }
                }
                .pickerStyle(.segmented)
            } header: {
                Text("전송 방식")
            } footer: {
                Text(transportFooter)
            }

            if settings.transport != .api {
                Section {
                    TextField("서버 주소 (예: 192.168.0.21)", text: $settings.remoteHost)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    TextField("포트 (비우면 \(settings.transport.defaultPort))", text: $settings.remotePort)
                        .keyboardType(.numberPad)
                    TextField(settings.transport == .ftp ? "사용자 (비우면 anonymous)" : "사용자", text: $settings.remoteUser)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("비밀번호", text: $settings.remotePassword)
                    if settings.transport == .smb {
                        TextField("공유 이름 (예: photos)", text: $settings.smbShare)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                    }
                    TextField(basePlaceholder, text: $settings.remoteBase)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    testButton
                    if settings.transport == .sftp {
                        Button("SSH 호스트 키 초기화") {
                            let port = Int(settings.remotePort) ?? TransportKind.sftp.defaultPort
                            UserDefaults.standard.removeObject(
                                forKey: TrustOnFirstUseValidator.storeKey(
                                    host: settings.remoteHost.trimmingCharacters(in: .whitespacesAndNewlines), port: port))
                            pingResult = "다음 접속 때 서버의 새 호스트 키를 기억합니다"
                        }
                    }
                } header: {
                    Text("\(settings.transport.label) 서버")
                } footer: {
                    Text("<저장 폴더>/<기기 이름>/<연>/<월>/ 에 원래 파일 이름으로 저장합니다. 같은 이름·같은 크기의 파일이 이미 있으면 보낸 것으로 칩니다.")
                }
            }

            Section {
                TextField("집 LAN 주소 (예: https://192.168.0.21)", text: $settings.serverURL)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                SecureField("업로드 토큰 (PHONE_UPLOAD_TOKEN)", text: $settings.token)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                if settings.transport == .api { testButton }
            } header: {
                Text(settings.transport == .api ? "myAgent 서버 · 집 LAN" : "myAgent 서버 · 집 LAN (선택)")
            } footer: {
                Text(settings.transport == .api
                     ? "집 와이파이에서 이 주소를 먼저 2~3초 안에 확인합니다. 닿으면 이 주소로 사진을 보냅니다."
                     : "넣어 두면 \(settings.transport.label)로 보낸 뒤 대시보드에 사진 스캔을 바로 요청합니다. 비워 두면 매일 새벽 스캔 때 나타납니다.")
            }

            Section {
                TextField("외부 주소 (예: https://….ngrok-free.dev)", text: $settings.externalURL)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                SecureField("대시보드 접속 토큰 (선택)", text: $settings.dashboardToken)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
            } header: {
                Text("집 밖 · 외부 ngrok 주소")
            } footer: {
                Text("집 LAN 주소에 연결되지 않으면 자동으로 이 주소로 전환해 사진을 보냅니다. 같은 기기 토큰(Bearer)으로 인증하고 ngrok-skip-browser-warning 헤더를 붙입니다.\n대시보드 접속 토큰은 위젯이 집 밖에서도 사무실·추천 사진을 갱신할 때만 쓰는 선택 항목입니다 (텔레그램으로 받은 링크의 ?token= 값). 비워 두면 위젯은 집 와이파이에서만 새로 갱신합니다.")
            }
        }
        .navigationTitle("서버")
        .navigationBarTitleDisplayMode(.inline)
    }

    private var testButton: some View {
        Group {
            Button {
                pinging = true
                Task {
                    pingResult = await uploader.ping()
                    pinging = false
                }
            } label: {
                HStack {
                    Text("연결 확인")
                    if pinging { Spacer(); ProgressView() }
                }
            }
            if !pingResult.isEmpty {
                Text(pingResult).font(.footnote)
            }
        }
    }

    private var basePlaceholder: String {
        switch settings.transport {
        case .sftp: return "저장 폴더 (예: /mnt/ssd/iPhone)"
        case .smb: return "저장 폴더 (공유 안, 비우면 iPhone)"
        default: return "저장 폴더 (비우면 iPhone)"
        }
    }

    private var transportFooter: String {
        switch settings.transport {
        case .api:
            return "myAgent 업로드 API. 앱을 닫아도 iOS가 이어서 보내고, 서버가 같은 사진을 한 번 더 걸러 냅니다. 보관함의 사진은 최신 촬영일 순으로 보냅니다."
        case .smb:
            return "윈도우 공유 폴더·NAS·Samba. 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        case .sftp:
            return "SSH 계정으로 보냅니다(암호화). 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        case .ftp:
            return "암호화되지 않으니 집 안 네트워크에서만 쓰세요. 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        }
    }
}

/// 설정 › 고급: 폴더 이름 · 위젯 · 원본 파일명 · 전송 기록
struct MaintenanceSettingsView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @State private var widgetStatus = ""
    @State private var widgetRefreshing = false
    @StateObject private var nameSyncer = OriginalNameSyncer()
    @State private var showNameSyncAlert = false
    @State private var showResetRecordsAlert = false
    private let appGroupDiagnostic = WidgetShared.diagnoseAppGroup()

    var body: some View {
        Form {
            Section {
                TextField("기기 이름", text: $settings.deviceName)
            } header: {
                Text("서버에 저장될 폴더 이름")
            } footer: {
                Text("서버의 iPhone/<기기 이름>/<연>/<월>/ 폴더에 저장됩니다.")
            }

            Section {
                LabeledContent("연결 경로") {
                    Text(uploader.routeLabel).foregroundStyle(.secondary)
                }
                Button {
                    widgetRefreshing = true
                    Task {
                        let outcome = await WidgetBridge.refresh(force: true)
                        widgetStatus = outcome.message
                        widgetRefreshing = false
                    }
                } label: {
                    HStack {
                        Text("위젯 데이터 지금 새로고침")
                        if widgetRefreshing { Spacer(); ProgressView() }
                    }
                }
                if !widgetStatus.isEmpty {
                    Text(widgetStatus).font(.footnote).foregroundStyle(.secondary)
                }
                Text(appGroupDiagnosticText)
                    .font(.footnote)
                    .foregroundStyle(appGroupDiagnostic.connected ? Color.secondary : Color.orange)
            } header: {
                Text("홈 화면 위젯 (가상 사무실 · 추천 사진)")
            } footer: {
                Text("App Group(\(WidgetShared.defaultAppGroup))에 사무실 상태와 추천 사진 캐시를 저장해 위젯과 나눕니다. 민감 사진은 위젯에 넣지 않습니다. App Group 이 연결되지 않으면 홈 화면 위젯을 길게 눌러 ‘위젯 편집’에서 주소·토큰을 직접 입력하세요. 위젯 추가 방법은 WIDGET_SETUP.md 를 보세요.")
            }

            Section {
                Button {
                    nameSyncer.start(uploadedIds: uploader.sentIds)
                } label: {
                    HStack {
                        Label("원본 파일명 동기화", systemImage: "tag")
                        if nameSyncer.running { Spacer(); ProgressView() }
                    }
                }
                .disabled(nameSyncer.running || !uploader.isAuthorized)
                if nameSyncer.running {
                    VStack(alignment: .leading, spacing: 6) {
                        ProgressView(value: Double(nameSyncer.processed),
                                     total: Double(max(nameSyncer.total, 1)))
                        HStack {
                            Text("\(nameSyncer.processed) / \(nameSyncer.total) · \(nameSyncer.status)")
                                .font(.footnote).foregroundStyle(.secondary)
                            Spacer()
                            Button("취소", role: .cancel) { nameSyncer.cancel() }
                                .font(.footnote)
                        }
                    }
                } else if let summary = nameSyncer.summary {
                    Text(summary.headline).font(.footnote).foregroundStyle(.secondary)
                    if !summary.cancelled, summary.sent > 0 {
                        Text(summary.detail).font(.caption2).foregroundStyle(.secondary)
                    }
                }
                if !nameSyncer.running, nameSyncer.status.hasPrefix("서버에 올라간") {
                    Text(nameSyncer.status).font(.footnote).foregroundStyle(.secondary)
                }
                if let error = nameSyncer.lastError {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
            } header: {
                Text("원본 파일명")
            } footer: {
                Text("이미 서버에 올라간 사진의 내용(SHA-256)과 아이폰 원래 파일 이름만 보내서, 서버에 IMG_1234.JPG 같은 기본 이름으로 저장된 파일을 원래 이름으로 바꿉니다. 사진을 다시 올리지 않습니다. 장소·내용을 붙인 이름(IMG_6861_지스타치킨.JPG 등)은 그대로 두고, 같은 이름이 있으면 덮어쓰지 않습니다. 사진이 많으면 시간이 걸릴 수 있어요 (진행률 표시·취소 가능).")
            }

            recordsSection
        }
        .navigationTitle("고급")
        .navigationBarTitleDisplayMode(.inline)
        .onChange(of: nameSyncer.finishedTick) { _, _ in
            if nameSyncer.summary != nil { showNameSyncAlert = true }
        }
        .alert("원본 파일명 동기화", isPresented: $showNameSyncAlert) {
            Button("확인", role: .cancel) {}
        } message: {
            if let summary = nameSyncer.summary {
                Text(summary.headline + "\n" + summary.detail)
            }
        }
    }

    private var appGroupDiagnosticText: String {
        if appGroupDiagnostic.connected, let name = appGroupDiagnostic.groupName {
            return "App Group: 연결됨 (\(name))"
        }
        return "App Group: 없음 (Sideloadly 무료 계정 등) — 홈 화면 위젯 길게 누르기 › 위젯 편집에서 주소·토큰을 직접 입력해 주세요."
    }

    /// 설정 → 기록: 서버 기록과 다시 맞추기 · 로컬 기록 초기화 후 다시 맞추기 (진행·결과를 버튼 바로 아래에 표시)
    private var recordsSection: some View {
        Section {
            LabeledContent("전송 완료로 기록된 사진", value: "\(uploader.uploadedCount)개")
            LabeledContent("기기 ID") {
                Text(settings.deviceId).font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
            }
            resyncButton
            resetRecordsButton
            recordSyncResultText
        } header: {
            Text("기록")
        } footer: {
            Text("‘서버 기록과 다시 맞추기’는 아직 기록되지 않은 사진 중 서버가 이미 받은 사진을 확인해 기록에 더합니다. ‘로컬 기록 초기화 후 다시 맞추기’는 이 아이폰의 전송 기록을 완전히 비운 뒤 서버 기록으로 다시 채웁니다. 기기 ID·서버 주소·토큰은 유지됩니다.")
        }
    }

    private var resyncButton: some View {
        Button {
            Task { await uploader.resyncWithServer() }
        } label: {
            HStack {
                Label("서버 기록과 다시 맞추기", systemImage: "arrow.triangle.2.circlepath")
                if uploader.recordSyncMode == .resync { Spacer(); ProgressView() }
            }
        }
        .disabled(uploader.recordSyncRunning)
    }

    private var resetRecordsButton: some View {
        Button(role: .destructive) {
            showResetRecordsAlert = true
        } label: {
            HStack {
                Label("로컬 기록 초기화 후 다시 맞추기", systemImage: "trash")
                if uploader.recordSyncMode == .reset { Spacer(); ProgressView() }
            }
        }
        .disabled(uploader.recordSyncRunning)
        .alert("로컬 기록을 초기화할까요?", isPresented: $showResetRecordsAlert) {
            Button("초기화 후 다시 맞추기", role: .destructive) {
                Task { await uploader.resetLocalRecordsAndResync() }
            }
            Button("취소", role: .cancel) {}
        } message: {
            Text("이 아이폰에 저장된 ‘전송 완료’ 기록을 모두 비운 뒤, 서버가 이 기기에서 받은 기록을 다시 받아 채웁니다. 기기 ID·서버 주소·토큰은 그대로 두며 사진을 다시 올리지는 않습니다.")
        }
    }

    @ViewBuilder private var recordSyncResultText: some View {
        if uploader.recordSyncRunning {
            Text(uploader.recordSyncStatus.isEmpty ? "서버에 연결하는 중…" : uploader.recordSyncStatus)
                .font(.footnote).foregroundStyle(.secondary)
        } else if let error = uploader.recordSyncError {
            Text(error).font(.footnote).foregroundStyle(.red)
        } else if !uploader.recordSyncStatus.isEmpty {
            Text(uploader.recordSyncStatus).font(.footnote).foregroundStyle(.secondary)
        }
    }
}

/// 앱 번들(Info.plist)에서 읽는 버전 정보 — 새 IPA 를 설치하면 빌드마다 자동으로 바뀝니다.
/// CI 는 CURRENT_PROJECT_VERSION 을 Actions 실행 번호로 넣으므로 빌드 번호 = `MyAgentPhotos-<번호>.ipa` 의 번호입니다.
enum AppVersion {
    /// 표시 이름 (myAgent 사진)
    static var appName: String {
        (Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
            ?? (Bundle.main.object(forInfoDictionaryKey: "CFBundleName") as? String)
            ?? "myAgent 사진"
    }

    /// 버전 (CFBundleShortVersionString, 예: 1.0)
    static var short: String {
        (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "—"
    }

    /// 빌드 번호 (CFBundleVersion, 예: 42)
    static var build: String {
        (Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String) ?? "—"
    }

    /// 한눈에 보는 "1.0 (42)" 형식
    static var display: String { "\(short) (\(build))" }

    static var bundleId: String { Bundle.main.bundleIdentifier ?? "com.myagent.photos" }
}

/// 설정 › 정보: 앱 이름 · 버전 · 빌드 번호. 값은 모두 앱 번들(Info.plist)에서 읽습니다.
struct AppInfoView: View {
    @EnvironmentObject var settings: AppSettings

    var body: some View {
        Form {
            Section {
                VStack(spacing: 6) {
                    Text(AppVersion.appName)
                        .font(.title3.weight(.semibold))
                    Text("버전 \(AppVersion.display)")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                        .textSelection(.enabled)
                        .accessibilityLabel("버전 \(AppVersion.short), 빌드 \(AppVersion.build)")
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 10)
            }

            Section {
                LabeledContent("앱 이름", value: AppVersion.appName)
                LabeledContent("버전 (빌드)", value: AppVersion.display)
                LabeledContent("버전", value: AppVersion.short)
                LabeledContent("빌드 번호", value: AppVersion.build)
            } header: {
                Text("버전 정보")
            } footer: {
                Text("값은 앱 번들(Info.plist)에서 읽습니다. `MyAgentPhotos-<번호>.ipa` 의 번호가 빌드 번호입니다.")
            }

            Section {
                LabeledContent("번들 ID") {
                    Text(AppVersion.bundleId)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                LabeledContent("집 LAN 주소") {
                    Text(serverURLText)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                if !settings.externalURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    LabeledContent("외부 주소") {
                        Text(settings.externalURL)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
            } header: {
                Text("연결")
            }
        }
        .navigationTitle("정보")
        .navigationBarTitleDisplayMode(.inline)
    }

    private var serverURLText: String {
        let text = settings.serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        return text.isEmpty ? "설정 안 함" : text
    }
}
