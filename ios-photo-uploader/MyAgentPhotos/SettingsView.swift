import SwiftUI

struct SettingsView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @Environment(\.dismiss) private var dismiss
    @State private var pingResult = ""
    @State private var pinging = false
    @State private var widgetStatus = ""
    @State private var widgetRefreshing = false
    @State private var showQRScanner = false
    @StateObject private var nameSyncer = OriginalNameSyncer()
    @State private var showNameSyncAlert = false
    @State private var showResetRecordsAlert = false
    private let appGroupDiagnostic = WidgetShared.diagnoseAppGroup()

    var body: some View {
        NavigationStack {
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
                    Button {
                        showQRScanner = true
                    } label: {
                        Label("QR 코드로 연결", systemImage: "qrcode.viewfinder")
                    }
                } header: {
                    Text("빠른 연결")
                } footer: {
                    Text("대시보드 관리자 화면(설정 → 아이폰 앱 QR 연결)에 뜨는 QR 코드를 한 번 찍으면 집 LAN 주소·외부 주소·업로드 토큰이 자동으로 입력됩니다. QR 코드는 5분 동안 한 번만 쓸 수 있습니다.")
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

                Section {
                    Toggle("셀룰러 데이터로도 전송", isOn: $settings.allowCellular)
                        .onChange(of: settings.allowCellular) {
                            Task { await Uploader.shared.cellularSettingChanged() }
                        }
                    Toggle("동영상도 전송", isOn: $settings.includeVideos)
                } header: {
                    Text("전송")
                } footer: {
                    Text("끄면 와이파이에서만 보냅니다. 개인용 핫스팟과 저데이터 모드의 와이파이도 데이터로 봅니다. 집 밖에서 외부(ngrok) 주소로 올리려면 이 항목을 켜세요.")
                }

                screenSection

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
            .navigationTitle("설정")
            .navigationBarTitleDisplayMode(.inline)
            .sheet(isPresented: $showQRScanner) {
                QRCodePairingSheet()
                    .environmentObject(settings)
            }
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
            .toolbar {
                Button("완료") {
                    dismiss()
                    Task { await uploader.sync(reason: "설정 변경") }
                }
            }
        }
    }

    private var appGroupDiagnosticText: String {
        if appGroupDiagnostic.connected, let name = appGroupDiagnostic.groupName {
            return "App Group: 연결됨 (\(name))"
        }
        return "App Group: 없음 (Sideloadly 무료 계정 등) — 홈 화면 위젯 길게 누르기 › 위젯 편집에서 주소·토큰을 직접 입력해 주세요."
    }

    /// 설정 → 화면: 전송 중 화면 자동 잠금 방지 토글
    private var screenSection: some View {
        Section {
            Toggle("전송 중 화면 켜 두기", isOn: $settings.keepScreenOn)
                .onChange(of: settings.keepScreenOn) { _, _ in
                    uploader.refreshIdleTimer()
                }
        } header: {
            Text("화면")
        } footer: {
            Text("사진 전송이 실제로 진행되는 동안 화면이 자동으로 꺼지지 않게 합니다. 끄면 화면 잠금 시 사진 내보내기가 멈출 수 있어요.")
        }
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
