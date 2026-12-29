import { createApp } from 'vue'
import { createPinia } from 'pinia'
import './overlay/overlay.css'
import OverlayApp from './overlay/OverlayApp.vue'

const app = createApp(OverlayApp)
app.use(createPinia())
app.mount('#overlay-app')
