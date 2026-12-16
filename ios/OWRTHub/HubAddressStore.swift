import Foundation
import Combine

/// Ошибки адреса Hub с понятным русским описанием.
enum HubAddressError: LocalizedError {
    case empty
    case invalidURL
    case notHTTPS

    var errorDescription: String? {
        switch self {
        case .empty:
            return "Введите адрес Hub."
        case .invalidURL:
            return "Некорректный адрес. Пример: https://hub.example.com"
        case .notHTTPS:
            return "Поддерживается только HTTPS. Добавьте https:// в начало адреса."
        }
    }
}

/// Хранит адрес Hub в UserDefaults и отвечает за нормализацию ввода.
/// Пароли и токены сессии здесь не сохраняются — только адрес.
final class HubAddressStore: ObservableObject {
    @Published private(set) var hubURL: URL?

    private static let storageKey = "owrt.hub.url.v1"

    init() {
        if let raw = UserDefaults.standard.string(forKey: Self.storageKey),
           let url = try? Self.normalizeOrThrow(raw) {
            hubURL = url
        } else {
            hubURL = nil
        }
    }

    /// Сохраняет введённый адрес после валидации и возвращает нормализованный URL.
    @discardableResult
    func save(_ raw: String) throws -> URL {
        let url = try Self.normalizeOrThrow(raw)
        hubURL = url
        UserDefaults.standard.set(url.absoluteString, forKey: Self.storageKey)
        return url
    }

    /// Удаляет сохранённый адрес (смена Hub).
    func clear() {
        hubURL = nil
        UserDefaults.standard.removeObject(forKey: Self.storageKey)
    }

    /// Приводит произвольный ввод к чистому HTTPS-origin Hub.
    /// Допускается как голый host, так и полный https:// URL (порт поддерживается).
    static func normalizeOrThrow(_ raw: String) throws -> URL {
        var value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { throw HubAddressError.empty }

        // Убираем возможный путь/query/фрагмент, оставляем только origin.
        if !value.lowercased().hasPrefix("http://") && !value.lowercased().hasPrefix("https://") {
            value = "https://" + value
        }

        guard let comps = URLComponents(string: value),
              let scheme = comps.scheme?.lowercased(),
              let host = comps.host, !host.isEmpty else {
            throw HubAddressError.invalidURL
        }

        guard scheme == "https" else { throw HubAddressError.notHTTPS }

        // Не разрешаем логин/пароль, встроенные в адрес.
        guard comps.user == nil, comps.password == nil else {
            throw HubAddressError.invalidURL
        }

        var origin = URLComponents()
        origin.scheme = "https"
        origin.host = host
        origin.port = comps.port
        guard let url = origin.url, url.absoluteString.hasPrefix("https://") else {
            throw HubAddressError.invalidURL
        }
        return url
    }
}
