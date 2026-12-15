import SwiftUI

struct SettingsView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @Environment(\.dismiss) private var dismiss
    @State private var pingResult = ""
    @State private var pinging = false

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
                    TextField("http://192.168.0.21:5000", text: $settings.serverURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("업로드 토큰 (PHONE_UPLOAD_TOKEN)", text: $settings.token)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    if settings.transport == .api { testButton }
                } header: {
                    Text(settings.transport == .api ? "myAgent 서버" : "myAgent 서버 (선택)")
                } footer: {
                    Text(settings.transport == .api
                         ? "집 와이파이에서는 라즈베리파이의 내부 주소(http)를, 밖에서도 보내려면 https 주소(ngrok 등)를 넣으세요."
                         : "넣어 두면 \(settings.transport.label)로 보낸 뒤 대시보드에 사진 스캔을 바로 요청합니다. 비워 두면 매일 새벽 스캔 때 나타납니다.")
                }

                Section {
                    Toggle("셀룰러 데이터로도 전송", isOn: $settings.allowCellular)
                    Toggle("동영상도 전송", isOn: $settings.includeVideos)
                } header: {
                    Text("전송")
                } footer: {
                    Text("끄면 와이파이에서만 보냅니다. 개인용 핫스팟과 저데이터 모드의 와이파이도 데이터로 봅니다.")
                }

                Section {
                    TextField("기기 이름", text: $settings.deviceName)
                } header: {
                    Text("서버에 저장될 폴더 이름")
                } footer: {
                    Text("서버의 iPhone/<기기 이름>/<연>/<월>/ 폴더에 저장됩니다.")
                }

                Section("기록") {
                    LabeledContent("전송 완료로 기록된 사진", value: "\(uploader.uploadedCount)개")
                    LabeledContent("기기 ID") {
                        Text(settings.deviceId).font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
                    }
                    Button("서버 기록과 다시 맞추기") {
                        Task { await uploader.resyncWithServer() }
                    }
                }
            }
            .navigationTitle("설정")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                Button("완료") {
                    dismiss()
                    Task { await uploader.sync(reason: "설정 변경") }
                }
            }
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
            return "myAgent 업로드 API. 앱을 닫아도 iOS가 이어서 보내고, 서버가 같은 사진을 한 번 더 걸러 냅니다."
        case .smb:
            return "윈도우 공유 폴더·NAS·Samba. 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        case .sftp:
            return "SSH 계정으로 보냅니다(암호화). 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        case .ftp:
            return "암호화되지 않으니 집 안 네트워크에서만 쓰세요. 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 보냅니다."
        }
    }
}
