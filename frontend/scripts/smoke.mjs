import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createMemoryHistory, createRouter } from 'vue-router'
import { getSession, getToken, getUserInfo, setToken, setUserInfo } from '../src/utils/auth.js'

function storage() {
  const data = new Map()
  return {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: (key) => data.delete(key)
  }
}

globalThis.localStorage = storage()
globalThis.sessionStorage = storage()

const { useUser } = await import('../src/utils/user.js')
const state = useUser()
const student = { id: 1, username: 'student', name: 'Student', role: 'student' }
const admin = { id: 2, username: 'admin', name: 'Admin', role: 'admin' }

// Old browser-only session data must not grant access to protected pages.
sessionStorage.setItem('smart-lab-session-v1', JSON.stringify(admin))
assert.equal(getSession(), null)
setUserInfo(student)
assert.equal(getSession(), null)

state.saveLoginData({ token: 'student-token', user: student })
assert.equal(getToken(), 'student-token')
assert.equal(getSession().id, student.id)
assert.equal(state.userInfo.value.role, 'student')
assert.throws(() => state.saveLoginData({ token: '', user: admin }))
assert.equal(getSession().id, student.id)

state.updateUser({ ...student, name: 'Updated' })
assert.equal(getUserInfo().name, 'Updated')
assert.equal(state.userInfo.value.name, 'Updated')
setUserInfo({ ...student, name: 'Reloaded' })
state.reloadUser()
assert.equal(state.userInfo.value.name, 'Reloaded')

state.clearLoginData()
assert.equal(getToken(), null)
assert.equal(getUserInfo(), null)
assert.equal(state.userInfo.value, null)

setToken('cached-token')
localStorage.setItem('userInfo', '{invalid')
assert.equal(getUserInfo(), null)
assert.equal(getSession(), null)
setUserInfo({ ...student, id: '1' })
assert.equal(getSession(), null)
setUserInfo({ ...student, role: 'unknown' })
assert.equal(getSession(), null)
state.clearLoginData()

// Exercise the actual route guards without loading page components.
let source = readFileSync(new URL('../src/router/index.js', import.meta.url), 'utf8')
source = source
  .replace(/^import .*$/gm, '')
  .replace(
    /\(\) => import\('[^']+'\)/g,
    '() => Promise.resolve({ default: { render: () => null } })'
  )
  .replace('import.meta.env.BASE_URL', "'/'")
  .replace('export default router', 'return router')
const router = new Function('createRouter', 'createWebHistory', 'getSession', source)(
  createRouter,
  createMemoryHistory,
  getSession
)

await router.push('/manager/reservation-manage')
assert.equal(router.currentRoute.value.path, '/login')
assert.equal(router.currentRoute.value.query.redirect, '/manager/reservation-manage')

state.saveLoginData({ token: 'student-token', user: student })
await router.push('/manager/reservation-manage')
assert.equal(router.currentRoute.value.path, '/manager/home')
await router.push('/manager/lab-equipment?lab_id=9')
assert.equal(router.currentRoute.value.name, 'LabEquipment')

state.saveLoginData({ token: 'admin-token', user: admin })
await router.push('/manager/reservation-manage')
assert.equal(router.currentRoute.value.name, 'ReservationManage')
await router.push('/login')
assert.equal(router.currentRoute.value.path, '/manager/home')
await router.push('/manager/equipment')
assert.equal(router.currentRoute.value.path, '/manager/labs')

state.clearLoginData()
await router.push('/manager/bookings')
assert.equal(router.currentRoute.value.path, '/login')
assert.equal(state.userInfo.value, null)

console.log('Account state and route permission checks passed.')
