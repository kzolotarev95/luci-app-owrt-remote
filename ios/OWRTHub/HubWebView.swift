import SwiftUI
import WebKit
import SafariServices
import os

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

        // IPA (WKWebView) не даёт Service Worker/PushManager/Notification, поэтому
        // Hub сообщает «открой с экрана Домой» — неверно для установленного IPA.
        // Подменяем подсказку понятным статусом и отсылаем к списку событий Hub.
        config.userContentController.addUserScript(Coordinator.notificationHintFixScript)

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

        /// Диагностика навигации. Логирует только безопасные поля: хост,
        /// тип перехода и признак основного фрейма. Пароли, cookies и токены
        /// CAPTCHA (в т.ч. `g-recaptcha-response`) сюда не попадают.
        private static let diagnostics = Logger(subsystem: "ru.owrthub.app", category: "HubWebView")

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

        /// Подмена подсказок Web Push для IPA. WKWebView на iPhone не даёт
        /// Service Worker, PushManager и Notification, поэтому Hub предлагает
        /// «открыть с экрана Домой» — для установленного IPA это неверно.
        /// Скрипт заменяет такую подсказку понятным статусом и отсылает к уже
        /// встроенному списку событий Hub (#notifyList, раздел «Уведомления»).
        static let notificationHintFixScript = WKUserScript(
            source: """
            (function () {
              if (window.__owrtHubIpaNotifyFix) return;
              window.__owrtHubIpaNotifyFix = true;

              var IPA_HINT = 'В IPA push-уведомления недоступны: WKWebView на iPhone не даёт Service Worker и Push API. События Hub видны в списке ниже.';
              var IPA_MSG = 'В IPA push недоступен: WKWebView не даёт Service Worker, PushManager и Notification. События Hub доступны в списке ниже (раздел «Уведомления»).';
              var IPA_STATUS = 'Push недоступен в IPA: WKWebView не даёт Service Worker, PushManager и Notification. События Hub — в списке ниже.';

              function misleading(text) {
                if (!text) return false;
                var lower = String(text).toLowerCase();
                return lower.indexOf('домой') >= 0
                  || lower.indexOf('home screen') >= 0
                  || lower.indexOf('открой hub через safari') >= 0
                  || lower.indexOf('не дал push api') >= 0
                  || lower.indexOf('на ios включай') >= 0
                  || lower.indexOf('на iphone включай') >= 0;
              }

              function fix() {
                var hint = document.getElementById('notifyHint') || document.querySelector('.notifyHint');
                if (hint && misleading(hint.textContent)) hint.textContent = IPA_HINT;

                var status = document.getElementById('notifyStatus');
                if (status && misleading(status.textContent)) {
                  var text = String(status.textContent || '');
                  var index = text.indexOf('Текущее состояние');
                  var diagnostic = index >= 0 ? ' ' + text.slice(index) : '';
                  status.textContent = IPA_STATUS + diagnostic;
                }

                var msg = document.getElementById('routerMsg');
                if (msg && misleading(msg.textContent)) msg.textContent = IPA_MSG;

                var button = document.getElementById('notifyEnable');
                if (button && String(button.textContent || '').toLowerCase().indexOf('добавь на экран') >= 0) {
                  button.textContent = 'Push недоступен';
                }
              }

              function start() {
                var root = document.documentElement || document;
                if (root && window.MutationObserver) {
                  new MutationObserver(fix).observe(root, { subtree: true, childList: true, characterData: true });
                }
                fix();
              }

              if (document.documentElement) start();
              else document.addEventListener('DOMContentLoaded', start);
            })();
            """,
            injectionTime: .atDocumentEnd,
            forMainFrameOnly: false
        )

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
            logNavigation(navigationAction)

            guard let url = navigationAction.request.url else {
                decisionHandler(.cancel)
                return
            }

            // 1. Новое окно: target="_blank" / window.open — кадра назначения
            //    ещё нет. Same-origin загружаем в текущий webView (LuCI/SSH/
            //    заметки через прокси Hub), внешнее — во внешний браузер.
            if navigationAction.targetFrame == nil {
                if isInternal(url) {
                    webView.load(navigationAction.request)
                } else {
                    openExternally(url)
                }
                decisionHandler(.cancel)
                return
            }

            // 2. Вложенный фрейм (iframe, не основной документ): разрешаем
            //    загрузку на месте. Здесь живут кросс-доменные виджеты
            //    reCAPTCHA v2/v3 (https://www.google.com/recaptcha/...). Их
            //    нельзя отменять и уводить в Safari, иначе вход с капчей
            //    ломается, а штатная проверка CAPTCHA не выполнится.
            if navigationAction.targetFrame?.isMainFrame == false {
                decisionHandler(.allow)
                return
            }

            // 3. Основной фрейм.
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

        // MARK: - Диагностика

        /// Логирует только безопасные поля навигации: хост, тип перехода,
        /// признак основного фрейма. Полный URL, query, пароли, cookies и
        /// токены CAPTCHA намеренно не логируются.
        private func logNavigation(_ action: WKNavigationAction) {
            guard let url = action.request.url else { return }
            let host = url.host ?? url.scheme ?? "<none>"
            let type = Self.describe(action.navigationType)
            let mainFrame = action.targetFrame?.isMainFrame ?? false
            Self.diagnostics.info(
                "navigation host=\(host, privacy: .public) type=\(type, privacy: .public) mainFrame=\(mainFrame, privacy: .public)"
            )
        }

        private static func describe(_ type: WKNavigationType) -> String {
            switch type {
            case .linkActivated: return "linkActivated"
            case .formSubmitted: return "formSubmitted"
            case .backForward: return "backForward"
            case .reload: return "reload"
            case .formResubmitted: return "formResubmitted"
            case .other: return "other"
            @unknown default: return "unknown"
            }
        }

        // MARK: - Ошибки

        static func translate(_ error: Error) -> HubWebError? {
            let ns = error as NSError
            if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled {
                return nil // пользователь отменил/переход — не ошибка
            }
            // Логируем только домен и код ошибки; userInfo (может содержать
            // failingURL/query) и localizedDescription не логируются.
            Self.diagnostics.error(
                "load error domain=\(ns.domain, privacy: .public) code=\(ns.code, privacy: .public)"
            )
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
