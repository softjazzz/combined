// 设计评审专用。合成病例 MDT-S01，对应 fixtures/workflow.json，未接业务接口。
const $ = id => document.getElementById(id)
const setup = $('setup')
const detail = $('detail')
const badge = (text, tone = 'info') => `<span class="mq-status mq-status--${tone}">${text}</span>`
const stat = (n, label) => `<div><b>${n}</b><small>${label}</small></div>`
const scopes = {
  A: { time: '08-04 09:00', docs: 4, gaps: 3, trend: '88 → 142', departments: '肾内科' },
  B: { time: '08-06 14:00', docs: 6, gaps: 2, trend: '88 → 142 → 131', departments: '心内科　肾内科　麻醉科' },
}
let active = 'B'
let selected = 'B'
let state

function prepare(key, changed) {
  selected = key
  const scope = scopes[key]
  const late = key === 'B'
  for (const id of ['A', 'B']) $('anchor' + id).setAttribute('aria-pressed', String(key === id))
  $('recheck').hidden = !changed
  $('rechecked').checked = false
  $('generate').disabled = changed
  $('departments').textContent = scope.departments
  $('clues').innerHTML = `
    <p>${badge('检验报告')}肌酐 ${scope.trend} μmol/L</p>
    <p>${late ? badge('检查报告') + '08-05 心脏超声 · LVEF 38%' : badge('病历未见','warning') + '未见心脏超声报告'}</p>
    <p>${badge('数据异常','warning')}08-03 病程转述与检验报告数值不一致</p>
    <p>${badge('资料缺口','warning')}凝血结果缺失，用药停用时间未明确</p>`
  $('counts').innerHTML = stat(scope.docs, '份关键文书精读') + stat(1, '份文书略读')
    + stat(1, '项检验趋势') + stat(scope.gaps, '项资料缺口')
}

function openSetup() {
  prepare(active, false)
  setup.showModal()
  setup.scrollTop = 0
  $('anchor' + active).focus({ preventScroll: true })
}
for (const id of ['A', 'B']) $('anchor' + id).onclick = () => {
  if (selected !== id) prepare(id, true)
}
$('rechecked').onchange = () => { $('generate').disabled = !$('rechecked').checked }
$('cancel').onclick = () => setup.close()
$('restart').onclick = openSetup
$('generate').onclick = () => {
  active = selected
  setup.close()
  reset()
  window.scrollTo(0, 0)
}

function pop(title, text, action, callback) {
  $('detail-title').textContent = title
  $('detail-text').textContent = text
  $('detail-actions').innerHTML = '<button class="mq-btn">关闭</button>'
  $('detail-actions').firstChild.onclick = () => detail.close()
  if (action) {
    const button = document.createElement('button')
    button.className = 'mq-btn mq-btn--primary'
    button.textContent = action
    button.onclick = () => { detail.close(); callback() }
    $('detail-actions').append(button)
  }
  detail.showModal()
}
function reset() {
  state = { pending: active === 'B', unread: true, stage: 'draft', policy: 'single' }
  render()
}
function locate(id) {
  const target = $(id)
  target.focus({ preventScroll: true })
  target.scrollIntoView({ block: 'center' })
}
const titles = ['病情概要','诊疗经过','关键检查检验','诊断与鉴别','当前治疗与反应','既往会诊意见','难点与拟讨论问题','各科关注点','资料缺口']
function render() {
  const late = active === 'B'
  const scope = scopes[active]
  const {pending, unread, stage, policy} = state
  const done = stage === 'reviewed'
  const second = stage === 'second'
  const readonly = policy === 'readonly'
  const total = late ? 2 : 1
  const left = Number(pending) + Number(unread)
  const locked = done || second || readonly
  $('status').className = 'mq-status mq-status--' + (done ? 'success' : 'warning')
  $('status').textContent = done ? '已审核 · 演示' : second ? '待科主任二审' : '草稿 · 待审核'
  $('approve').disabled = done || left > 0 || readonly
  $('approve').textContent = second ? '模拟主任复签' : done ? '已审核' : policy === 'double' ? '提交初审' : '审核通过'
  $('copy').disabled = $('export').disabled = !done
  const source = '<button class="link" data-act="source">查看原文</button>'
  const alert = `<div class="box ${unread ? 'warn' : 'mq-soft'}" id="alert" tabindex="-1">
      <div class="row"><strong>3a　数据异常提示</strong>${badge(unread ? '疑为记录错误' : '已阅 · 不作依据',unread?'warning':'success')}</div>
      <p>08-03 病程转述肌酐 14.2 μmol/L，与检验报告 142 μmol/L 不一致。转述值未用于正文。</p>
      <div class="row"><button class="link" data-act="evidence">核对两处来源</button>
      ${unread && !locked ? '<button class="mq-btn" data-act="ack">标记已阅</button>' : ''}</div></div>`
  const issue = pending ? `<div id="sentence" tabindex="-1" class="box warn">
      ${badge('引用待确认','warning')}　近 24 小时未再出现胸闷。
      <p>晨间查房记录未覆盖完整的 24 小时。</p>
      <div class="row">${source}${readonly ? '' : '<button class="link" data-act="edit">修改此句</button><button class="link" data-act="confirm">确认无误</button>'}</div></div>`
    : late ? `<p>${badge('已修改','success')}　晨间查房时未诉胸闷。 ${source}</p>` : ''
  const sections = [
    `<p>住院期间肌酐出现变化，${late ? '心脏超声报告已出，拟结合心肾功能变化讨论。' : '当前时点未见心脏超声报告。'}</p>${issue}`,
    `<p>08-02　首次肌酐结果为 88 μmol/L。</p><p>08-03　复查结果为 142 μmol/L，病程转述存在差异。</p>${late ? '<p>08-05　肌酐复查 131 μmol/L，10:00 收到心脏超声报告。</p>' : ''}`,
    `<div class="scroll"><table class="mq-table"><thead><tr><th>肌酐 · μmol/L</th><th>08-02 08:00</th><th>08-03 08:00</th>${late?'<th>08-05 08:00</th>':''}</tr></thead>
      <tbody><tr><td>检验报告</td><td>88</td><td>142</td>${late?'<td>131</td>':''}</tr></tbody></table></div>
      <p class="muted">样例未提供报告参考范围，未推断异常方向。</p>
      ${late ? '<p>08-05 10:00　心脏超声记录 LVEF 38%。 <button class="link" data-act="echo">心脏超声报告</button></p>' : ''}${alert}`,
    '<p>本交互样例未提供可核实的诊断条目。完整诊断排版见 MDT-S02 两档样稿。</p>',
    '<p>用药停用时间未明确，无法仅凭现有资料确认在用状态。</p>',
    late ? '<p>08-04　肾内科会诊。样例未提供该次会诊的落实记录。</p>' : '<p>未见本次回放可纳入的既往会诊意见。</p>',
    `<p>01　心功能与肾功能变化如何影响后续评估？</p><p class="muted">肌酐 ${scope.trend} μmol/L。${late?'心脏超声记录 LVEF 38%。':'心脏超声资料缺失。'}</p>
      <p>02　围术期需重点核对哪些用药风险？</p>
      <div class="mq-soft box"><strong>7a　用药风险提示</strong><p>停用时间未明确，现有资料不足以判断用药时序。仅供讨论，未采纳的提示默认不进入导出正文。</p></div>`,
    `<p>肾内科　肌酐变化与记录差异。</p>${late ? '<p>心内科　心脏超声结果与心功能变化。</p><p>麻醉科　用药史与凝血结果缺口。</p>' : ''}`,
    `<p>${badge('质控资料不足','warning')}　凝血结果缺失</p><p>${badge('科室清单未见项','warning')}　用药停用时间未明确${late ? '' : '，未见心脏超声报告'}</p>`,
  ]
  const links = titles.map((t,i) => `<a href="#sec${i}" class="${(i===0 && pending)||(i===2 && unread)?'flag':''}"><span class="mq-mono">0${i+1}</span>${t}</a>`).join('')
  const reason = readonly ? '当前角色只可查看材料。' : done ? '已完成模拟签署，正文已锁定。' : second ? '已初审，须由另一位有权限的科主任复签。' : left ? '全部处理后才可审核。审核前不可复制、导出。' : '请核对正文后再签署。'
  $('review').innerHTML = `
    <div class="hero">
      <div>
        <small>回放 · 截至 2026-${scope.time}　 /　心血管内科　 /　院内标准版 V1</small>
        <h2>心肾功能变化与围术期用药评估</h2>
        <p>01　心功能与肾功能变化如何影响后续评估？</p>
        <p>02　围术期需重点核对哪些用药风险？</p>
        <small>拟请科室　${scope.departments}</small>
      </div>
      <div class="metrics">${stat(scope.docs+1,'参考文书')}${stat(late?3:2,'检验记录')}${stat(Number(pending),'待确认句')}${stat(scope.gaps,'资料缺口')}</div>
    </div>
    <div class="layout">
      <nav class="mq-card" aria-label="材料目录"><h3>材料目录</h3>${links}</nav>
      <article class="mq-card">
        <details class="mini-nav"><summary>材料目录</summary><nav>${links}</nav></details>
        ${sections.map((text,i)=>`<section id="sec${i}"><h3><span class="num">0${i+1}　</span>${titles[i]}</h3>${text}</section>`).join('')}
      </article>
      <aside id="queue" tabindex="-1">
        <details open class="mq-card pad" id="checklist">
          <summary>审核进度　${total-left} / ${total}</summary>
          <progress value="${total-left}" max="${total}" aria-label="已处理问题"></progress>
          ${pending ? `<button class="link queue" data-act="sentence">${badge('待确认','warning')}胸闷的时间范围</button>` : ''}
          ${unread ? `<button class="link queue" data-act="alert">${badge('未阅','warning')}肌酐记录不一致</button>` : ''}
          <p class="muted">${reason}</p>
        </details>
        <details class="mq-card pad" id="comparison"><summary>实际会诊意见 · 回放对照</summary><p id="opinion"></p>
          <p class="muted">仅供审核对照，不进入生成输入、正文或导出件。</p></details>
        <div class="mq-card pad"><h3>资料缺口 · ${scope.gaps}</h3>
          <p>凝血结果缺失</p><p>用药停用时间未明确</p>${late?'':'<p>未见心脏超声报告</p>'}
          <button class="link" data-act="gaps">查看第 9 节</button></div>
        <div class="mq-soft pad"><label for="policy">演示身份与审核流程</label>
          <select id="policy" class="mq-input" ${done || second?'disabled':''}>
            <option value="single">主治医师 · 单审</option>
            <option value="double">主治医师 · 需主任复签</option>
            <option value="readonly">受邀成员 · 仅查看</option>
          </select>
          <p class="muted">AI 辅助生成，以原始病历为准。${done?'已模拟审核。':'尚未完成审核。'}</p>
          <button class="link" data-act="reset">重置当前样稿</button>
        </div>
      </aside>
    </div>`
  $('policy').value = policy
  $('policy').onchange = event => { state.policy = event.target.value; render(); $('policy').focus() }
  $('comparison').ontoggle = event => {
    const opinion = event.target.querySelector('p')
    opinion.textContent = !event.target.open ? '' : late ? '【合成对照 B】已讨论心肾功能变化和围术期用药。' : '【合成对照 A】已讨论肌酐变化。'
  }
}
function returnToList() {
  render()
  if (state.unread || state.pending) locate('queue')
  else $('approve').focus()
}
$('review').onclick = event => {
  const action = event.target.closest('button')?.dataset.act
  switch (action) {
    case 'alert': case 'sentence': locate(action); break
    case 'gaps': locate('sec8'); break
    case 'source': pop('查房记录 · 08-06 08:00','晨间查房时未诉胸闷。'); break
    case 'echo': pop('心脏超声 · 08-05 10:00','报告节选　LVEF 38%。'); break
    case 'evidence': pop('08-03 肌酐记录对照','08:00 检验报告为 142 μmol/L。10:00 病程转述为 14.2 μmol/L。两处不一致，材料仅引用检验报告。'); break
    case 'confirm': pop('证据范围不足','晨间一次查房不能证实近 24 小时的情况。本样稿未提供其他证据，请修改此句。'); break
    case 'edit':
      pop('修改此句','合成原文仅覆盖一次查房。将此句改为「晨间查房时未诉胸闷。」','采用原句',() => { state.pending = false; returnToList() })
      break
    case 'ack': state.unread = false; returnToList(); break
    case 'reset': reset(); window.scrollTo(0,0); break
  }
}
$('approve').onclick = () => {
  const initial = state.policy === 'double' && state.stage === 'draft'
  pop($('approve').textContent,initial ? '初审后锁定正文，待另一位科主任复签。' : '仅模拟本版本的审核流程，不产生实际签名。','模拟签署',() => {
    state.stage = initial ? 'second' : 'reviewed'
    render()
    $(initial ? 'approve' : 'export').focus()
  })
}
$('copy').onclick = () => pop('复制失败演示','离线样稿未接入服务，未写入剪贴板。审核状态保留。')
$('export').onclick = () => pop('导出失败演示','Word 和 PDF 导出服务未接入，没有下载文件。重试时需重新验证权限。')
reset()
openSetup()
