import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import '@fontsource/jetbrains-mono/600.css'
import '@fontsource/jetbrains-mono/700.css'
import './index.css'
import App from './App.tsx'
import { applyUiConfig } from './config/uiConfig'
import { initTheme } from './store/themeStore'
import { initDensity } from './store/uiPreferencesStore'

// Apply any user-edited public/ui-config.json overrides (colors/font sizes)
// before the first paint, so there's no flash of default-theme content.
// initTheme()/initDensity() run after, so a choice made in Settings takes
// precedence over ui-config.json on every subsequent load.
applyUiConfig().finally(() => {
  initTheme()
  initDensity()
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
})
