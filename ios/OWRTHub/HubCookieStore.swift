import Foundation
import WebKit

/// Управляет «подсказкой» standalone-клиента в общем хранилище cookies.
///
/// Сервер OWRT Hub (`maybe_serve_ios_install`) отдаёт экран установки PWA,
/// если User-Agent похож на iPhone/iPad и cookie `owrt_remote_ios_app`
/// не равен `standalone`. Родному WKWebView этот экран не нужен, поэтому
/// перед первой навигацией мы предзаполняем cookie для домена Hub.
///
/// Cookie `owrt_remote_ios_app` — это только подсказка интерфейса, а не
/// токен входа: авторизация по-прежнему проверяется сервером по HttpOnly
/// cookie сессии, которую приложение не читает и не хранит.
enum HubCookieStore {
    static let standaloneHintName = "owrt_remote_ios_app"
    static let standaloneHintValue = "standalone"

    /// Cookie домена по умолчанию (`.default()`) делится с HTTPCookieStorage.shared,
    /// поэтому синхронная запись видна следующей навигации WKWebView.
    static func seedStandaloneCookie(for hubURL: URL) {
        guard let host = hubURL.host else { return }

        var props: [HTTPCookiePropertyKey: Any] = [
            .name: standaloneHintName,
            .value: standaloneHintValue,
            .domain: cookieDomain(for: host),
            .path: "/",
            .secure: "TRUE",
            .sameSitePolicy: "lax"
        ]
        // WKWebView/HTTPCookieStorage ожидает дату истечения в разумных пределах.
        props[.expires] = Date().addingTimeInterval(60 * 60 * 24 * 30)

        if let cookie = HTTPCookie(properties: props) {
            HTTPCookieStorage.shared.setCookie(cookie)
        }
    }

    /// Удаляет cookies конкретного Hub (используется при смене адреса).
    static func clearCookies(for hubURL: URL) {
        guard let host = hubURL.host?.lowercased() else { return }
        guard let cookies = HTTPCookieStorage.shared.cookies else { return }
        for cookie in cookies {
            let domain = normalizedDomain(cookie.domain)
            if domain == host || domain.hasSuffix(".\(host)") {
                HTTPCookieStorage.shared.deleteCookie(cookie)
            }
        }
    }

    /// Домен для cookie: имя хоста получает ведущую точку (доменный cookie,
    /// действует на поддомены), IP-адрес — без точки (host-only cookie).
    private static func cookieDomain(for host: String) -> String {
        if isIPAddress(host) { return host }
        return ".\(host)"
    }

    private static func normalizedDomain(_ domain: String) -> String {
        domain.hasPrefix(".") ? String(domain.dropFirst()) : domain
    }

    private static func isIPAddress(_ host: String) -> Bool {
        if host.contains(":") { return true } // IPv6 literal
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return false }
        return parts.allSatisfy { part in
            guard let value = Int(part), value >= 0, value <= 255 else { return false }
            return true
        }
    }
}
