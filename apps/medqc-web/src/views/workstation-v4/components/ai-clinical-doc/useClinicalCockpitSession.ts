/**
 * 临床查房驾驶舱会话态管理（隐私与账号严格隔离）。
 *
 * 合规红线：
 * 1. 仅在当前登录会话内保存「星标病例」与「医生已核实项」；
 * 2. sessionStorage 仅写入不可逆短哈希键（userHash / caseHash / itemId），
 *    绝不向浏览器存储写入患者姓名、住院号、诊断或病历正文；
 * 3. 三文书接力载荷严格保存在内存，按 caseKey 绑定，切换患者或账号时自动清空。
 */
import { computed, reactive, ref, watch } from 'vue'
import { getActivePinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'

const SESSION_KEY_PREFIX = 'medqc_cockpit_v1_'

export interface DischargeHandoffSupplement {
  id: string
  text: string
  category: 'pending_intent' | 'doctor_confirmed_fact'
  sourceLabel: string
}

export interface WardRoundHandoffNote {
  id: string
  text: string
  sourceLabel: string
}

interface PersistedCockpitSession {
  stars: string[]
  verified: Record<string, string[]>
}

function fnv1aHash(input: string): string {
  let hash = 0x811c9dc5
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }
  return (hash >>> 0).toString(36)
}

export function stableHandoffId(prefix: string, content: string): string {
  return `${prefix}-${fnv1aHash(content.trim())}`
}

function extractActorIdentity(user: unknown): string {
  if (!user || typeof user !== 'object') return ''
  const u = user as { id?: string | number; email?: string }
  const id = String(u.id ?? '').trim()
  if (id && id.toLowerCase() !== 'unknown') return id
  const email = String(u.email ?? '').trim()
  return email
}

function currentActorKey(): string {
  try {
    if (!getActivePinia()) return 'anon'
    const auth = useAuthStore()
    const raw = extractActorIdentity(auth.user)
    return raw ? fnv1aHash(`actor:${raw}`) : 'anon'
  } catch {
    return 'anon'
  }
}

function caseToken(caseKey: string): string {
  return fnv1aHash(`case:${caseKey.trim()}`)
}

function storageKey(actorHash: string): string {
  return `${SESSION_KEY_PREFIX}${actorHash}`
}

function safeReadSession(actorHash: string): PersistedCockpitSession {
  // 匿名或未确认真实账号身份时仅停留在内存，不读取/不共享浏览器会话存储
  if (!actorHash || actorHash === 'anon' || typeof window === 'undefined' || !window.sessionStorage) {
    return { stars: [], verified: {} }
  }
  try {
    const raw = window.sessionStorage.getItem(storageKey(actorHash))
    if (!raw) return { stars: [], verified: {} }
    const parsed = JSON.parse(raw) as Partial<PersistedCockpitSession>
    return {
      stars: Array.isArray(parsed.stars) ? parsed.stars.filter((s): s is string => typeof s === 'string') : [],
      verified:
        parsed.verified && typeof parsed.verified === 'object'
          ? Object.fromEntries(
              Object.entries(parsed.verified).map(([k, v]) => [
                k,
                Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [],
              ]),
            )
          : {},
    }
  } catch {
    return { stars: [], verified: {} }
  }
}

function safeWriteSession(actorHash: string, payload: PersistedCockpitSession): void {
  if (!actorHash || actorHash === 'anon' || typeof window === 'undefined' || !window.sessionStorage) return
  try {
    window.sessionStorage.setItem(storageKey(actorHash), JSON.stringify(payload))
  } catch {
    // 隐私模式或存储受限时静默降级为纯内存
  }
}

export function clearAllCockpitSessionStorage(): void {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    const toRemove: string[] = []
    for (let i = 0; i < window.sessionStorage.length; i += 1) {
      const k = window.sessionStorage.key(i)
      if (k && k.startsWith(SESSION_KEY_PREFIX)) toRemove.push(k)
    }
    for (const k of toRemove) window.sessionStorage.removeItem(k)
  } catch {
    // ignore
  }
}

export function useClinicalCockpitSession() {
  const actorHash = ref(currentActorKey())
  const initial = safeReadSession(actorHash.value)

  const starredTokens = reactive(new Set<string>(initial.stars))
  const verifiedByCase = reactive<Record<string, string[]>>({ ...initial.verified })

  // 三文书会话内接力载荷（仅存内存，严禁写入浏览器存储，切患者严格清空）
  const mdtHandoff = ref<{ caseKey: string; points: string[] } | null>(null)
  const dischargeHandoff = ref<{ caseKey: string; items: DischargeHandoffSupplement[] } | null>(null)
  const wardRoundHandoff = ref<{ caseKey: string; items: WardRoundHandoffNote[] } | null>(null)

  function persist() {
    safeWriteSession(actorHash.value, {
      stars: Array.from(starredTokens),
      verified: Object.fromEntries(
        Object.entries(verifiedByCase).map(([k, v]) => [k, [...v]]),
      ),
    })
  }

  function resetAllForActorChange(nextActor: string) {
    actorHash.value = nextActor
    starredTokens.clear()
    for (const k of Object.keys(verifiedByCase)) delete verifiedByCase[k]
    mdtHandoff.value = null
    dischargeHandoff.value = null
    wardRoundHandoff.value = null
    if (nextActor === 'anon') {
      clearAllCockpitSessionStorage()
      return
    }
    const loaded = safeReadSession(nextActor)
    for (const s of loaded.stars) starredTokens.add(s)
    Object.assign(verifiedByCase, loaded.verified)
  }

  // 监听账号变更或退出登录，立即清空并隔离
  try {
    if (getActivePinia()) {
      const auth = useAuthStore()
      watch(
        () => extractActorIdentity(auth.user),
        (nextUser) => {
          const nextHash = nextUser ? fnv1aHash(`actor:${nextUser}`) : 'anon'
          if (nextHash !== actorHash.value) {
            resetAllForActorChange(nextHash)
          }
        },
      )
    }
  } catch {
    // 单元测试无 Pinia 时静默跳过
  }

  function isStarred(caseKey: string): boolean {
    if (!caseKey) return false
    return starredTokens.has(caseToken(caseKey))
  }

  function toggleStar(caseKey: string): boolean {
    if (!caseKey) return false
    const tok = caseToken(caseKey)
    if (starredTokens.has(tok)) {
      starredTokens.delete(tok)
      persist()
      return false
    }
    starredTokens.add(tok)
    persist()
    return true
  }

  function getVerifiedPlanIds(caseKey: string): string[] {
    if (!caseKey) return []
    return verifiedByCase[caseToken(caseKey)] ?? []
  }

  function togglePlanVerified(caseKey: string, itemId: string): boolean {
    if (!caseKey || !itemId) return false
    const tok = caseToken(caseKey)
    const current = new Set(verifiedByCase[tok] ?? [])
    let nextState = false
    if (current.has(itemId)) {
      current.delete(itemId)
      nextState = false
    } else {
      current.add(itemId)
      nextState = true
    }
    verifiedByCase[tok] = Array.from(current)
    persist()
    return nextState
  }

  function clearCaseHandoffs(exceptCaseKey?: string) {
    if (!exceptCaseKey || mdtHandoff.value?.caseKey !== exceptCaseKey) {
      mdtHandoff.value = null
    }
    if (!exceptCaseKey || dischargeHandoff.value?.caseKey !== exceptCaseKey) {
      dischargeHandoff.value = null
    }
    if (!exceptCaseKey || wardRoundHandoff.value?.caseKey !== exceptCaseKey) {
      wardRoundHandoff.value = null
    }
  }

  function stageMdtPoints(caseKey: string, points: string[]) {
    const clean = Array.from(
      new Set(points.map((p) => p.trim()).filter(Boolean)),
    ).slice(0, 5)
    if (!caseKey || !clean.length) return
    mdtHandoff.value = { caseKey, points: clean }
  }

  function consumeMdtPoints(caseKey: string): string[] {
    if (!caseKey || mdtHandoff.value?.caseKey !== caseKey) return []
    const pts = [...mdtHandoff.value.points]
    mdtHandoff.value = null
    return pts
  }

  function stageDischargeSupplements(caseKey: string, items: DischargeHandoffSupplement[]) {
    if (!caseKey || !items.length) return
    const existing =
      dischargeHandoff.value?.caseKey === caseKey ? dischargeHandoff.value.items : []
    const byText = new Map<string, DischargeHandoffSupplement>()
    for (const item of [...existing, ...items]) {
      const cleanText = item.text.trim()
      if (!cleanText) continue
      byText.set(cleanText, { ...item, text: cleanText })
    }
    dischargeHandoff.value = { caseKey, items: Array.from(byText.values()).slice(0, 10) }
  }

  function getDischargeHandoff(caseKey: string): DischargeHandoffSupplement[] {
    if (!caseKey || dischargeHandoff.value?.caseKey !== caseKey) return []
    return dischargeHandoff.value.items
  }

  function clearDischargeHandoff(caseKey?: string) {
    if (!caseKey || dischargeHandoff.value?.caseKey === caseKey) {
      dischargeHandoff.value = null
    }
  }

  function stageWardRoundFollowups(caseKey: string, items: WardRoundHandoffNote[]) {
    if (!caseKey || !items.length) return
    const existing =
      wardRoundHandoff.value?.caseKey === caseKey ? wardRoundHandoff.value.items : []
    const byText = new Map<string, WardRoundHandoffNote>()
    for (const item of [...existing, ...items]) {
      const cleanText = item.text.trim()
      if (!cleanText) continue
      byText.set(cleanText, { ...item, text: cleanText })
    }
    wardRoundHandoff.value = { caseKey, items: Array.from(byText.values()).slice(0, 10) }
  }

  function getWardRoundHandoff(caseKey: string): WardRoundHandoffNote[] {
    if (!caseKey || wardRoundHandoff.value?.caseKey !== caseKey) return []
    return wardRoundHandoff.value.items
  }

  function clearWardRoundHandoff(caseKey?: string) {
    if (!caseKey || wardRoundHandoff.value?.caseKey === caseKey) {
      wardRoundHandoff.value = null
    }
  }

  const starredCount = computed(() => starredTokens.size)

  return {
    starredCount,
    isStarred,
    toggleStar,
    getVerifiedPlanIds,
    togglePlanVerified,
    clearCaseHandoffs,
    stageMdtPoints,
    consumeMdtPoints,
    stageDischargeSupplements,
    getDischargeHandoff,
    clearDischargeHandoff,
    stageWardRoundFollowups,
    getWardRoundHandoff,
    clearWardRoundHandoff,
  }
}
