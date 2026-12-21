import { createApp } from 'vue'
import App from './App.vue'
import router from './router'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import {
  ArrowRight,
  Calendar,
  ChatDotRound,
  Checked,
  Clock,
  Connection,
  Cpu,
  DataAnalysis,
  Grid,
  Hide,
  House,
  InfoFilled,
  Location,
  Menu,
  Monitor,
  OfficeBuilding,
  Plus,
  Right,
  Search,
  SwitchButton,
  User,
  View
} from '@element-plus/icons-vue'
import '@/assets/css/global.css'

const app = createApp(App)

app.use(ElementPlus, {
  locale: zhCn
})
app.use(router)

for (const component of [
  ArrowRight,
  Calendar,
  ChatDotRound,
  Checked,
  Clock,
  Connection,
  Cpu,
  DataAnalysis,
  Grid,
  Hide,
  House,
  InfoFilled,
  Location,
  Menu,
  Monitor,
  OfficeBuilding,
  Plus,
  Right,
  Search,
  SwitchButton,
  User,
  View
])
  app.component(component.name, component)
app.mount('#app')
