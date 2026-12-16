import SwiftUI

struct ContentView: View {
    @StateObject private var store = HubAddressStore()
    @State private var activeURL: URL?

    var body: some View {
        Group {
            if let url = activeURL {
                HubWebContainerView(hubURL: url, onChangeHub: { changeHub() })
            } else if let saved = store.hubURL {
                HubWebContainerView(hubURL: saved, onChangeHub: { changeHub() })
            } else {
                HubConnectView(store: store) { url in
                    activeURL = url
                }
            }
        }
    }

    /// Смена Hub: очищаем cookies старого Hub (чтобы не переиспользовать
    /// завершённую сессию), сбрасываем адрес и возвращаемся к экрану ввода.
    private func changeHub() {
        if let old = activeURL ?? store.hubURL {
            HubCookieStore.clearCookies(for: old)
        }
        store.clear()
        activeURL = nil
    }
}
