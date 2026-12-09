import SwiftUI

/// Экран первого запуска / смены адреса: поле HTTPS-адреса Hub и кнопка подключения.
struct HubConnectView: View {
    @ObservedObject var store: HubAddressStore
    let onConnect: (URL) -> Void

    @State private var address: String = ""
    @State private var validationError: String?

    var body: some View {
        ZStack {
            LinearGradient(
                colors: [Color(.systemBackground), Color(.secondarySystemBackground)],
                startPoint: .top,
                endPoint: .bottom
            )
            .ignoresSafeArea()

            ScrollView {
                VStack(spacing: 22) {
                    Spacer(minLength: 24)

                    VStack(spacing: 10) {
                        Image(systemName: "bolt.fill")
                            .font(.system(size: 44, weight: .semibold))
                            .foregroundStyle(Color(red: 0.77, green: 0.93, blue: 0.20))
                            .frame(width: 84, height: 84)
                            .background(Color(red: 0.77, green: 0.93, blue: 0.20).opacity(0.15))
                            .clipShape(RoundedRectangle(cornerRadius: 22, style: .continuous))

                        Text("OWRT Hub")
                            .font(.largeTitle.bold())

                        Text("Введите HTTPS-адрес вашего Hub, чтобы открыть панель управления.")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                    }

                    VStack(alignment: .leading, spacing: 8) {
                        TextField("https://hub.example.com", text: $address)
                            .textContentType(.URL)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .padding(12)
                            .background(Color(.secondarySystemBackground))
                            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))

                        if let error = validationError {
                            Text(error)
                                .font(.footnote)
                                .foregroundStyle(.red)
                        }
                    }

                    Button {
                        connect()
                    } label: {
                        Text("Подключиться")
                            .font(.headline)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 12)
                    }
                    .buttonStyle(.borderedProminent)
                    .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))

                    Text("Адрес сохраняется только на этом устройстве. Логин и пароль вводятся в форме Hub и приложением не сохраняются.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)

                    Spacer(minLength: 24)
                }
                .padding(.horizontal, 24)
                .frame(maxWidth: 480)
                .frame(maxWidth: .infinity)
            }
            .scrollDismissesKeyboard(.interactively)
        }
        .onAppear {
            if address.isEmpty, let saved = store.hubURL {
                address = saved.absoluteString
            }
        }
    }

    private func connect() {
        do {
            let url = try store.save(address)
            validationError = nil
            onConnect(url)
        } catch {
            validationError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
        }
    }
}
