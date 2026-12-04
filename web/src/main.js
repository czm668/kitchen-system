import { createApp } from 'vue'
import App from './App.vue'
import './styles/fonts.css'
import './styles/theme.css'

// 挂载前先把主题定下来：等到 onMounted 才设会让浅色主题闪一下深色底色
const saved = localStorage.getItem('kitchen.theme')
if (saved && saved !== 'auto') {
  document.documentElement.setAttribute('data-theme', saved)
}

createApp(App).mount('#app')

// 契约 §6：rise-in 仅「首次进入页面」播放一次；路由切换 (:key 重建) 后不再重播。
// 首次进入时 body 无 data-nav，CSS 允许入场；一旦 hash 变化即打标记。
window.addEventListener('hashchange', () => {
  document.body.setAttribute('data-nav', '1')
})
