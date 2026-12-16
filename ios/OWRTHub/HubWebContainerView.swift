import SwiftUI

/// Контейнер панели Hub: webView + нижняя панель навигации + оверлей ошибок.
struct HubWebContainerView: View {
    let hubURL: URL
    let onChangeHub: () -> Void

    @StateObject private var state = WebViewState()

    var body: some View {
        ZStack(alignment: .bottom) {
            // Фон на случай прозрачных участков webView. В тёмной теме совпадает
            // с тёмной темой Hub, поэтому по краям не остаётся полос/рамок.
            Color(.systemBackground).ignoresSafeArea()

            // Веб-контент растянут от края до края (под вырезом и индикатором
            // Home). WKWebView сам добавляет safe-area inset содержимому
            // (contentInsetAdjustmentBehavior = .automatic), поэтому заголовки
            // не уезжают под вырез, а фон страницы заполняет края.
            HubWebView(hubURL: hubURL, state: state)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .ignoresSafeArea()

            // Нижняя панель: кнопки выше индикатора Home, материал тянется до
            // нижнего края экрана.
            HubWebToolbar(state: state, hubURL: hubURL, onChangeHub: onChangeHub)
        }
        .overlay(alignment: .bottom) {
            if let error = state.lastError {
                HubWebErrorBanner(error: error) {
                    state.reload()
                } onChangeHub: {
                    onChangeHub()
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 8)
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .animation(.easeInOut(duration: 0.2), value: state.lastError)
        .preferredColorScheme(.dark)
    }
}

/// Нижняя панель: назад/вперёд/домой/обновить + меню (выйти/сменить адрес).
struct HubWebToolbar: View {
    @ObservedObject var state: WebViewState
    let hubURL: URL
    let onChangeHub: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            if state.isLoading {
                ProgressView(value: state.estimatedProgress, total: 1)
                    .progressViewStyle(.linear)
                    .tint(.accentColor)
            }
            HStack(spacing: 4) {
                Button {
                    state.goBack()
                } label: {
                    Image(systemName: "chevron.left")
                        .frame(maxWidth: .infinity)
                }
                .disabled(!state.canGoBack)

                Button {
                    state.goForward()
                } label: {
                    Image(systemName: "chevron.right")
                        .frame(maxWidth: .infinity)
                }
                .disabled(!state.canGoForward)

                Button {
                    state.goHome(hubURL)
                } label: {
                    Image(systemName: "house")
                        .frame(maxWidth: .infinity)
                }

                Button {
                    if state.isLoading { state.stop() } else { state.reload() }
                } label: {
                    Image(systemName: state.isLoading ? "xmark" : "arrow.clockwise")
                        .frame(maxWidth: .infinity)
                }

                Menu {
                    Button {
                        state.logout(hubURL)
                    } label: {
                        Label("Выйти из Hub", systemImage: "rectangle.portrait.and.arrow.right")
                    }
                    Button(role: .destructive) {
                        onChangeHub()
                    } label: {
                        Label("Сменить адрес Hub", systemImage: "gear")
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .frame(maxWidth: .infinity)
                }
            }
            .font(.system(size: 19, weight: .medium))
            .foregroundStyle(.primary)
            .padding(.vertical, 10)
            .padding(.horizontal, 8)
            .background(.bar, ignoresSafeAreaEdges: .bottom)
        }
    }
}

/// Баннер ошибки соединения с объяснением и действиями.
struct HubWebErrorBanner: View {
    let error: HubWebError
    let onRetry: () -> Void
    let onChangeHub: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .foregroundStyle(.orange)
                Text(error.title)
                    .font(.headline)
            }
            Text(error.message)
                .font(.subheadline)
                .foregroundStyle(.secondary)
            HStack(spacing: 10) {
                Button("Повторить", action: onRetry)
                    .buttonStyle(.borderedProminent)
                Button("Изменить адрес", action: onChangeHub)
                    .buttonStyle(.bordered)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(14)
        .background(.regularMaterial)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .shadow(color: .black.opacity(0.15), radius: 12, y: 4)
    }
}
