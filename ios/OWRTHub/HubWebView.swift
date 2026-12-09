import SwiftUI
import WebKit
import SafariServices

/// Состояние навигации для панели инструментов.
final class WebViewState: ObservableObject {
    @Published var canGoBack = false
    @Published var canGoForward = false
    @Published var isLoading = false
    @Published var estimatedProgress: Double = 0
    @Published var currentURL: URL?
    @Published var lastError: HubWebError?

    weak var webView: WKWebView?

    func goBack() { webView?.goBack() }
    func goForward() { webView?.goForward() }
    func reload() { webView?.reload() }
    func stop() { webView?.stopLoading() }

    func goHome(_ url: URL) {
        HubCookieStore.seedStandaloneCookie(for: url)
        webView?.load(URLRequest(url: url))
    }

    func logout(_ url: URL) {
        // Сервер ревокирует сессию и перенаправляет на /login.
        var comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
        comps?.path = "/logout"
        if let logoutURL = comps?.url {
            webView?.load(URLRequest(url: logoutURL))
        }
    }
}

/// Понятная ошибка навигации для пользователя.
struct HubWebError: Identifiable, Equatable {
    let id = UUID()
    let title: String
    let message: String
    let underlyingCode: Int
}

/// WKWebView-обёртка для панели Hub.
struct HubWebView: UIViewRepresentable {
    let hubURL: URL
    @ObservedObject var state: WebViewState

    func makeCoordinator() -> Coordinator {
        Coordinator(hubURL: hubURL, state: state)
    }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        // Постоянное хранилище веб-данных: сессия Hub живёт между запусками.
        config.websiteDataStore = .default()
        config.defaultWebpagePreferences.allowsContentJavaScript = true
        config.allowsInlineMediaPlayback = true

        // Основной признак родного клиента (контракт с Hub): суффикс UA.
        // Серверный maybe_serve_ios_install и клиентский hub_ios_app_gate_head
        // по маркеру OWRTHubIOS/ пропускают экран установки PWA.
        // Важно: applicationNameForUserAgent добавляется к стандартному Safari UA,
        // поэтому токен iPhone/iPad сохраняется (нужен мобильной вёрстке).
        config.applicationNameForUserAgent = "OWRTHubIOS/1.0"

        // Запасной вариант (до деплоя патча Hub на VPS): сообщаем «standalone»,
        // чтобы старый гейт пропустил приложение и вёл same-origin target="_blank"
        // в текущем окне.
        config.userContentController.addUserScript(
            WKUserScript(
                source: Coordinator.standaloneSpoofScript,
                injectionTime: .atDocumentStart,
                forMainFrameOnly: false
            )
        )

        let webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = context.coordinator
        webView.uiDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = true
        webView.isOpaque = false

        context.coordinator.attach(to: webView)
        state.webView = webView

        HubCookieStore.seedStandaloneCookie(for: hubURL)
        webView.load(URLRequest(url: hubURL))
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        // При смене адреса перезагружаем webView на новый Hub.
        if context.coordinator.loadedURL != hubURL {
            context.coordinator.loadedURL = hubURL
            HubCookieStore.seedStandaloneCookie(for: hubURL)
            webView.load(URLRequest(url: hubURL))
        }
    }

    static func dismantleUIView(_ webView: WKWebView, coordinator: Coordinator) {
        coordinator.detach()
    }

    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate {
        var hubURL: URL
        var loadedURL: URL?
        var state: WebViewState

        private var observations: [NSKeyValueObservation] = []

        init(hubURL: URL, state: WebViewState) {
            self.hubURL = hubURL
            self.loadedURL = hubURL
            self.state = state
        }

        /// Скрипт на documentStart: WebKit не считает WKWebView «standalone»,
        /// поэтому подменяем `navigator.standalone`, чтобы гейт Hub пропустил
        /// приложение и включил обработку same-origin target="_blank".
        static let standaloneSpoofScript = """
        (function () {
          try {
            Object.defineProperty(Navigator.prototype, 'standalone', {
              get: function () { return true; },
              configurable: true
            });
          } catch (e) {}
        })();
        """

        func attach(to webView: WKWebView) {
            detach()
            observations = [
                webView.observe(\.canGoBack, options: [.initial, .new]) { [weak self] wv, _ in
                    self?.state.canGoBack = wv.canGoBack
                },
                webView.observe(\.canGoForward, options: [.initial, .new]) { [weak self] wv, _ in
                    self?.state.canGoForward = wv.canGoForward
                },
                webView.observe(\.isLoading, options: [.initial, .new]) { [weak self] wv, _ in
                    self?.state.isLoading = wv.isLoading
                },
                webView.observe(\.estimatedProgress, options: [.initial, .new]) { [weak self] wv, _ in
                    self?.state.estimatedProgress = wv.estimatedProgress
                },
                webView.observe(\.url, options: [.initial, .new]) { [weak self] wv, _ in
                    self?.state.currentURL = wv.url
                }
            ]
        }

        func detach() {
            observations.forEach { $0.invalidate() }
            observations.removeAll()
        }

        private func isInternal(_ url: URL) -> Bool {
            guard let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http" else {
                return false
            }
            // same-origin (схема + хост + порт) с настроенным Hub.
            if Self.origin(url) == Self.origin(hubURL) { return true }
            // Допускаем переход внутри текущего origin (на случай canonical
            // public_url и редиректов Hub на другой порт/хост).
            if let current = state.webView?.url, Self.origin(url) == Self.origin(current) {
                return true
            }
            return false
        }

        private static func origin(_ url: URL) -> String {
            var comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
            let scheme = comps?.scheme?.lowercased() ?? ""
            let host = comps?.host?.lowercased() ?? ""
            var value = "\(scheme)://\(host)"
            if let port = comps?.port { value += ":\(port)" }
            return value
        }

        private func openExternally(_ url: URL) {
            guard let scheme = url.scheme?.lowercased() else { return }
            let presenter = Self.topViewController()
            if scheme == "http" || scheme == "https" {
                let safari = SFSafariViewController(url: url)
                safari.preferredControlTintColor = .label
                presenter?.present(safari, animated: true)
            } else {
                UIApplication.shared.open(url)
            }
        }

        private static func topViewController() -> UIViewController? {
            let scenes = UIApplication.shared.connectedScenes
                .compactMap { $0 as? UIWindowScene }
            let keyWindow = scenes
                .flatMap { $0.windows }
                .first { $0.isKeyWindow }
            var top = keyWindow?.rootViewController
            while let presented = top?.presentedViewController { top = presented }
            return top
        }

        // MARK: - WKNavigationDelegate

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            guard let url = navigationAction.request.url else {
                decisionHandler(.cancel)
                return
            }
            // Начальная загрузка и переходы внутри Hub/LuCI идут в webView.
            if navigationAction.targetFrame == nil {
                // target="_blank" / window.open
                if isInternal(url) {
                    webView.load(navigationAction.request)
                } else {
                    openExternally(url)
                }
                decisionHandler(.cancel)
                return
            }
            if url.scheme?.lowercased() == "about" {
                decisionHandler(.allow)
                return
            }
            if isInternal(url) {
                decisionHandler(.allow)
            } else {
                openExternally(url)
                decisionHandler(.cancel)
            }
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationResponse: WKNavigationResponse,
            decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
        ) {
            decisionHandler(.allow)
        }

        func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
            state.lastError = nil
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            state.lastError = nil
        }

        func webView(
            _ webView: WKWebView,
            didFailProvisionalNavigation navigation: WKNavigation!,
            withError error: Error
        ) {
            state.lastError = Self.translate(error)
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            state.lastError = Self.translate(error)
        }

        // MARK: - WKUIDelegate

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            // Ловим window.open / target="_blank" до navigation delegate.
            if navigationAction.targetFrame == nil, let url = navigationAction.request.url {
                if isInternal(url) {
                    webView.load(navigationAction.request)
                } else {
                    openExternally(url)
                }
            }
            return nil
        }

        // MARK: - Ошибки

        static func translate(_ error: Error) -> HubWebError? {
            let ns = error as NSError
            if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled {
                return nil // пользователь отменил/переход — не ошибка
            }
            if ns.domain == NSURLErrorDomain {
                switch ns.code {
                case NSURLErrorCannotFindHost, NSURLErrorDNSLookupFailed:
                    return HubWebError(
                        title: "Адрес не найден",
                        message: "Не удалось разрешить имя сервера (ошибка DNS). Проверьте адрес Hub и подключение к интернету.",
                        underlyingCode: ns.code
                    )
                case NSURLErrorNotConnectedToInternet:
                    return HubWebError(
                        title: "Нет подключения",
                        message: "Устройство не подключено к интернету. Проверьте сеть и повторите.",
                        underlyingCode: ns.code
                    )
                case NSURLErrorServerCertificateUntrusted,
                     NSURLErrorServerCertificateHasUnknownRoot,
                     NSURLErrorServerCertificateNotYetValid,
                     NSURLErrorServerCertificateHasBadDate,
                     NSURLErrorClientCertificateRejected:
                    return HubWebError(
                        title: "Ошибка сертификата",
                        message: "Сертификат HTTPS не прошёл штатную проверку iOS. Проверьте, что сертификат Hub выпущен доверенным центром и не истёк.",
                        underlyingCode: ns.code
                    )
                case NSURLErrorTimedOut:
                    return HubWebError(
                        title: "Превышено время ожидания",
                        message: "Сервер не ответил вовремя. Проверьте адрес и доступность Hub.",
                        underlyingCode: ns.code
                    )
                case NSURLErrorCannotConnectToHost, NSURLErrorNetworkConnectionLost:
                    return HubWebError(
                        title: "Не удалось подключиться",
                        message: "Сервер недоступен или соединение прервано. Проверьте адрес и сеть.",
                        underlyingCode: ns.code
                    )
                case NSURLErrorUnsupportedURL:
                    return HubWebError(
                        title: "Некорректный адрес",
                        message: "Адрес не поддерживается. Проверьте, что введён корректный HTTPS-адрес.",
                        underlyingCode: ns.code
                    )
                default:
                    return HubWebError(
                        title: "Ошибка соединения",
                        message: "Не удалось открыть Hub (\(ns.code)). Повторите попытку или измените адрес.",
                        underlyingCode: ns.code
                    )
                }
            }
            return HubWebError(
                title: "Ошибка загрузки",
                message: error.localizedDescription,
                underlyingCode: ns.code
            )
        }
    }
}
