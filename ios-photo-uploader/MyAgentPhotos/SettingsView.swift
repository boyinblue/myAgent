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
                    TextField("http://192.168.0.10:5000", text: $settings.serverURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("업로드 토큰 (PHONE_UPLOAD_TOKEN)", text: $settings.token)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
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
                } header: {
                    Text("myAgent 서버")
                } footer: {
                    Text("집 와이파이에서는 라즈베리파이의 내부 주소(http)를, 밖에서도 보내려면 https 주소(ngrok 등)를 넣으세요.")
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
}
