import { useApi } from '../hooks/useApi'
import Panel, { CapacityBar, Sparkline } from './Panel'
import { useTranslation } from '../i18n'

function money(value: number | null | undefined) {
  return `$${(value || 0).toFixed(2)}`
}

// Stands in for a value from the slower second request: still loading, or failed
const missing = (failed: boolean) => (failed ? '—' : '…')

function LoadFailed({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <div role="alert" style={{ color: 'var(--hud-error)' }}>
      {t('dashboard.loadFailed')}
      <button className="ml-2 px-2 border cursor-pointer" style={{ borderColor: 'var(--hud-border)', color: 'var(--hud-primary)' }} onClick={onRetry}>
        {t('dashboard.retry')}
      </button>
    </div>
  )
}

function ExecutiveSummary({ summary, failed, onRetry }: { summary: any; failed: boolean; onRetry: () => void }) {
  const { t } = useTranslation()
  const loaded = !!summary

  const health = summary?.health || {}
  const spend = summary?.spend || {}
  const model = summary?.model || {}
  const risks = summary?.risks || {}
  const actions = summary?.actions || []

  const cards = [
    {
      label: t('dashboard.systemHealth'),
      value: `${health.broken || 0} / ${health.warnings || 0}`,
      meta: t('dashboard.brokenWarnings'),
      color: health.broken ? 'var(--hud-error)' : health.warnings ? 'var(--hud-warning)' : 'var(--hud-success)',
    },
    {
      label: t('dashboard.spendPulse'),
      value: money(spend.today_usd),
      meta: `${spend.trend_delta_usd >= 0 ? '+' : ''}${money(spend.trend_delta_usd)} ${t('dashboard.sevenDayDelta')}`,
      color: spend.trend_delta_usd > 0 ? 'var(--hud-warning)' : 'var(--hud-success)',
    },
    {
      label: t('dashboard.modelPulse'),
      value: model.top_model || '-',
      meta: `${model.top_provider || '-'} · ${(model.total_tokens || 0).toLocaleString()} ${t('dashboard.tokens')}`,
      color: 'var(--hud-primary)',
    },
    {
      label: t('dashboard.riskPulse'),
      value: `${risks.provider_warnings || 0} / ${risks.gateway_unavailable_tools || 0}`,
      meta: t('dashboard.providerGateway'),
      color: (risks.provider_warnings || risks.gateway_unavailable_tools) ? 'var(--hud-warning)' : 'var(--hud-success)',
    },
  ]

  return (
    <Panel title={t('dashboard.executiveSummary')} className="col-span-full">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-2 mb-3">
        {cards.map((card) => (
          <div key={card.label} className="p-2 border" style={{ borderColor: 'var(--hud-border)' }}>
            <div className="text-[11px] uppercase tracking-widest" style={{ color: 'var(--hud-text-dim)' }}>{card.label}</div>
            <div className="text-[15px] font-bold truncate" style={{ color: loaded ? card.color : 'var(--hud-text-dim)' }}>{loaded ? card.value : missing(failed)}</div>
            <div className="text-[11px] truncate" style={{ color: 'var(--hud-text-dim)' }}>{loaded ? card.meta : '\u00a0'}</div>
          </div>
        ))}
      </div>
      {/* Room for the top session and five actions, so the panels below never move */}
      <div className="text-[12px] min-h-[150px] sm:min-h-[132px]">
        {!loaded && (failed ? <LoadFailed onRetry={onRetry} /> : (
          <div className="animate-pulse" style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.collecting')}</div>
        ))}
        {spend.top_session?.title && (
          <div className="mb-2" style={{ color: 'var(--hud-text-dim)' }}>
            {t('dashboard.topCostSession')}: <span style={{ color: 'var(--hud-text)' }}>{spend.top_session.title}</span> {money(spend.top_session.cost_usd)}
          </div>
        )}
        {loaded && (
          <div className="space-y-1">
            {actions.length === 0 ? (
              <div style={{ color: 'var(--hud-success)' }}>{t('dashboard.noActionItems')}</div>
            ) : actions.slice(0, 5).map((action: any) => (
              <div key={`${action.source}:${action.label}`} className="flex items-center gap-2">
                <span style={{ color: action.severity === 'broken' ? 'var(--hud-error)' : 'var(--hud-warning)' }}>
                  {action.severity === 'broken' ? '!' : '•'}
                </span>
                <span className="font-medium">{action.label}</span>
                <span style={{ color: 'var(--hud-text-dim)' }}>{action.source}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </Panel>
  )
}

function IdentityBlock({ state, health }: { state: any; health: any }) {
  const { t } = useTranslation()
  const { config, sessions } = state
  const dr = sessions?.date_range
  const days = dr?.[0] ? Math.floor((new Date(dr[1]).getTime() - new Date(dr[0]).getTime()) / 86400000) + 1 : 0

  return (
    <div className="text-[13px] space-y-1 mb-4 p-3" style={{ background: 'var(--hud-bg-panel)', borderLeft: '3px solid var(--hud-primary)' }}>
      <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.designation')}</span>  <span className="font-bold gradient-text">HERMES</span></div>
      <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.substrate')}</span>  {config?.provider || '?'}/{config?.model || '?'}</div>
      <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.runtime')}</span>  {config?.backend || '—'}</div>
      {days > 0 && <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.conscious')}</span>  {days} {t('dashboard.days')} <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.since')} {new Date(dr![0]).toLocaleDateString()}</span></div>}
      {health?.state_db_size > 0 && (
        <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.brainSize')}</span>  {(health.state_db_size / 1048576).toFixed(1)} MB <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.statedb')}</span></div>
      )}
      {config?.toolsets?.length > 0 && (
        <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.interfaces')}</span>  {config.toolsets.join(', ')}</div>
      )}
      <div><span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.purpose')}</span>  {t('dashboard.learning')}</div>
    </div>
  )
}

function WhatIKnow({ sessions, skills }: { sessions: any; skills: any }) {
  const { t } = useTranslation()
  const sources = sessions?.by_source || {}
  const platformParts = Object.entries(sources).map(([k, v]) => `${v} via ${k}`)

  return (
    <Panel title={t('dashboard.whatIKnow')}>
      <div className="text-[13px] space-y-1.5">
        <div className="flex items-center gap-1">
          <span style={{ color: 'var(--hud-primary)' }}>◉</span>
          <span className="font-bold">{sessions?.total_sessions}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.conversationsHeld')}</span>
          {platformParts.length > 0 && <span style={{ color: 'var(--hud-text-dim)' }}>({platformParts.join(', ')})</span>}
        </div>
        <div className="flex items-center gap-1">
          <span style={{ color: 'var(--hud-primary)' }}>◉</span>
          <span className="font-bold">{(sessions?.total_messages || 0).toLocaleString()}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.messagesExchanged')}</span>
        </div>
        <div className="flex items-center gap-1">
          <span style={{ color: 'var(--hud-primary)' }}>◉</span>
          <span className="font-bold">{(sessions?.total_tool_calls || 0).toLocaleString()}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.actionsTaken')}</span>
        </div>
        <div className="flex items-center gap-1">
          <span style={{ color: 'var(--hud-primary)' }}>◉</span>
          <span className="font-bold">{skills?.total}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.skillsAcquired')}</span>
          <span style={{ color: 'var(--hud-primary-dim)' }}>({skills?.custom_count} {t('dashboard.selfTaught')})</span>
        </div>
        {skills?.category_counts && (
          <div style={{ color: 'var(--hud-text-dim)' }}>
            {t('dashboard.domains')}: {Object.entries(skills.category_counts as Record<string, number>)
              .sort((a: any, b: any) => b[1] - a[1])
              .slice(0, 4)
              .map(([c, n]) => `${c}:${n}`).join(', ')}
          </div>
        )}
        <div className="flex items-center gap-1">
          <span style={{ color: 'var(--hud-primary)' }}>◉</span>
          <span className="font-bold">{(sessions?.total_tokens || 0).toLocaleString()}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.tokensProcessed')}</span>
        </div>
      </div>
    </Panel>
  )
}

function WhatIRemember({ memory, user, corrections, sessions, failed }: { memory: any; user: any; corrections: any; sessions: any; failed: boolean }) {
  const { t } = useTranslation()
  const sev = corrections?.by_severity || {}
  const sevParts = []
  const dr = sessions?.date_range
  const days = dr?.[0] ? Math.floor((new Date(dr[1]).getTime() - new Date(dr[0]).getTime()) / 86400000) + 1 : 0
  const totalMessages = sessions?.total_messages || 0
  const totalCorrections = corrections ? corrections.total || 0 : missing(failed)

  if (sev.critical) sevParts.push(<span key="c" style={{ color: 'var(--hud-error)' }}>{sev.critical} {t('dashboard.critical')}</span>)
  if (sev.major) sevParts.push(<span key="m" style={{ color: 'var(--hud-warning)' }}>{sev.major} {t('dashboard.major')}</span>)
  if (sev.minor) sevParts.push(<span key="n" style={{ color: 'var(--hud-text-dim)' }}>{sev.minor} {t('dashboard.minor')}</span>)

  return (
    <Panel title={t('dashboard.whatIRemember')}>
      <CapacityBar value={memory?.total_chars || 0} max={memory?.max_chars || 2200} label={t('dashboard.memory')} />
      <CapacityBar value={user?.total_chars || 0} max={user?.max_chars || 1375} label={t('dashboard.user')} />
      {!(corrections?.total > 0) && <div className="mt-2 text-[13px]">{'\u00a0'}</div>}
      {corrections?.total > 0 && (
        <div className="mt-2 text-[13px] flex items-center gap-1">
          <span style={{ color: 'var(--hud-warning)' }}>◉</span>
          <span className="font-bold" style={{ color: 'var(--hud-warning)' }}>{corrections.total}</span>
          <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.mistakesRemembered')}</span>
          {sevParts.length > 0 && (
            <span style={{ color: 'var(--hud-text-dim)' }}>({sevParts.map((p, i) => <span key={i}>{i > 0 && ', '}{p}</span>)})</span>
          )}
          <span className="ml-1" style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.learnFromEvery')}</span>
        </div>
      )}
      <div className="mt-3 pt-3" style={{ borderTop: '1px solid var(--hud-border)' }}>
        <div className="grid grid-cols-3 gap-2 mb-3">
          {[
            [t('dashboard.messages'), totalMessages.toLocaleString()],
            [t('dashboard.days'), days.toLocaleString()],
            [t('dashboard.correctedTimes'), totalCorrections.toLocaleString()],
          ].map(([label, value]) => (
            <div key={String(label)} className="px-2 py-1.5 border" style={{ borderColor: 'var(--hud-border)', background: 'var(--hud-bg-panel)' }}>
              <div className="text-[10px] uppercase tracking-widest truncate" style={{ color: 'var(--hud-text-dim)' }}>{label}</div>
              <div className="text-[14px] font-bold" style={{ color: 'var(--hud-primary)' }}>{value}</div>
            </div>
          ))}
        </div>
        <div
          className="px-3 py-2 text-[13px] space-y-1"
          style={{
            borderLeft: '3px solid var(--hud-accent)',
            background: 'var(--hud-panel-alt, rgba(0,0,0,0.18))',
            color: 'var(--hud-primary)',
          }}
        >
          <div>{t('dashboard.processedThoughts')} {totalMessages.toLocaleString()} {t('dashboard.thoughtsAcross')} {days} {t('dashboard.days')}</div>
          <div>{t('dashboard.correctedTimes')} <span className="inline-block min-w-[2ch] text-center">{totalCorrections}</span> {t('dashboard.timesAndBetter')}</div>
          <div style={{ color: 'var(--hud-primary-dim)' }}>{t('dashboard.doNotForget')}</div>
          <div className="font-bold" style={{ color: 'var(--hud-accent)' }}>{t('dashboard.stillBecoming')}</div>
        </div>
      </div>
    </Panel>
  )
}

function WhatISee({ health, services, failed }: { health: any; services: any; failed: boolean }) {
  const { t } = useTranslation()
  const keys = health?.keys || []

  return (
    <Panel title={t('dashboard.whatISee')}>
      <div className="text-[13px] space-y-0.5 mb-2">
        {keys.map((k: any, i: number) => (
          <div key={i} className="flex items-center gap-1">
            <span style={{ color: k.present ? 'var(--hud-primary)' : 'var(--hud-text-dim)' }}>
              {k.present ? '◉' : '○'}
            </span>
            <span style={{ color: k.present ? 'var(--hud-text)' : 'var(--hud-text-dim)' }}>{k.name}</span>
            {!k.present && <span style={{ color: 'var(--hud-text-dim)' }}>({t('dashboard.dark')})</span>}
          </div>
        ))}
      </div>
      <div className="text-[13px] space-y-0.5">
        {/* Always three services */}
        {!services && [0, 1, 2].map(i => <div key={i} style={{ color: 'var(--hud-text-dim)' }}>{missing(failed)}</div>)}
        {services?.map((s: any, i: number) => (
          <div key={i} className="flex items-center gap-1">
            <span style={{ color: s.running ? 'var(--hud-secondary)' : 'var(--hud-text-dim)' }}>
              ▸
            </span>
            <span>{s.name}</span>
            {s.pid && <span style={{ color: 'var(--hud-text-dim)' }}>[{s.pid}]</span>}
            <span style={{ color: s.running ? 'var(--hud-primary)' : 'var(--hud-text-dim)' }}>
              {s.running ? t('dashboard.alive') : t('dashboard.silent')}
            </span>
          </div>
        ))}
      </div>
    </Panel>
  )
}

function WhatImLearning({ skills }: { skills: any }) {
  const { t } = useTranslation()
  const recent = skills?.recently_modified || []
  if (!recent.length) return null

  return (
    <Panel title={t('dashboard.whatImLearning')}>
      <div className="text-[13px] space-y-1.5">
        {recent.slice(0, 5).map((s: any) => (
          <div key={s.name} className="flex items-center gap-1">
            <span style={{ color: 'var(--hud-primary)' }}>◉</span>
            <span className="font-bold">{s.name}</span>
            <span style={{ color: 'var(--hud-text-dim)' }}>{s.category}</span>
            {s.is_custom && <span className="text-[13px]" style={{ color: 'var(--hud-primary-dim)' }}>({t('dashboard.selfTaught')})</span>}
          </div>
        ))}
      </div>
    </Panel>
  )
}

function WhatImWorkingOn({ projects, failed }: { projects: any; failed: boolean }) {
  const { t } = useTranslation()
  const all = projects?.projects || []
  const active = all.filter((p: any) => p.is_git && (p.activity_level === 'active' || p.dirty_files > 0))

  return (
    <Panel title={t('dashboard.whatImWorkingOn')}>
      <div className="text-[13px] space-y-1.5">
        {!active.length && (
          <div style={{ color: 'var(--hud-text-dim)' }}>{projects ? t('dashboard.noActiveProjects') : missing(failed)}</div>
        )}
        {active.map((p: any) => (
          <div key={p.name} className="flex items-center gap-1">
            <span style={{ color: 'var(--hud-primary)' }}>◆</span>
            <span className="font-bold">{p.name}</span>
            {p.dirty_files > 0 && <span style={{ color: 'var(--hud-warning)' }}>({p.dirty_files} {t('dashboard.inFlux')})</span>}
            {p.languages?.length > 0 && (
              <span style={{ color: 'var(--hud-text-dim)' }}>[{p.languages.slice(0, 3).join(', ')}]</span>
            )}
          </div>
        ))}
      </div>
    </Panel>
  )
}

function WhatRunsWhileYouSleep({ cron }: { cron: any }) {
  const { t } = useTranslation()
  const jobs = cron?.jobs || []
  if (!jobs.length) return null

  return (
    <Panel title={t('dashboard.whatRunsWhileYouSleep')}>
      <div className="text-[13px] space-y-1.5">
        {jobs.map((j: any) => (
          <div key={j.id} className="flex items-center gap-1">
            <span style={{ color: j.enabled ? 'var(--hud-secondary)' : 'var(--hud-text-dim)' }}>
              {j.enabled ? '◉' : '○'}
            </span>
            <span className="font-bold">{j.name}</span>
            <span style={{ color: 'var(--hud-text-dim)' }}>{t('dashboard.whatRunsWhileYouSleep')}</span>
            {j.paused_reason && <span style={{ color: 'var(--hud-text-dim)' }}>({t('dashboard.paused')})</span>}
            {j.last_error && <span style={{ color: 'var(--hud-error)' }}>✗ {t('dashboard.lastRunFailed')}</span>}
          </div>
        ))}
      </div>
    </Panel>
  )
}

function HowIThink({ sessions, toolUsage, failed }: { sessions: any; toolUsage: any; failed: boolean }) {
  const { t } = useTranslation()
  const top = Object.entries(toolUsage || {})
    .sort((a: any, b: any) => b[1] - a[1])
    .slice(0, 5) as [string, number][]
  // Keep its place while loading, but only if there are tool calls to show
  if (toolUsage ? !top.length : !sessions?.total_tool_calls) return null

  const maxVal = top[0]?.[1]

  return (
    <Panel title={t('dashboard.howIThink')}>
      {/* Room for five tools */}
      <div className="text-[13px] space-y-1 min-h-[114px]">
        {!toolUsage && <div style={{ color: 'var(--hud-text-dim)' }}>{missing(failed)}</div>}
        {top.map(([tool, count]) => {
          const pct = (count / maxVal) * 100
          return (
            <div key={tool} className="flex items-center gap-2">
              <span className="w-[130px] truncate" style={{ color: 'var(--hud-text)' }}>{tool}</span>
              <div className="flex-1 h-[5px]" style={{ background: 'var(--hud-bg-hover)' }}>
                <div style={{ width: `${pct}%`, height: '100%', background: 'linear-gradient(90deg, var(--hud-primary-dim), var(--hud-primary))' }} />
              </div>
              <span className="tabular-nums w-10 text-right" style={{ color: 'var(--hud-text-dim)' }}>{count}</span>
            </div>
          )
        })}
      </div>
    </Panel>
  )
}

function MyRhythm({ sessions }: { sessions: any }) {
  const { t } = useTranslation()
  const daily = sessions?.daily_stats || []
  if (!daily.length) return null
  const messages = daily.map((d: any) => d.messages)

  return (
    <Panel title={t('dashboard.myRhythm')}>
      <div className="mb-2">
        <Sparkline values={messages} width={400} height={50} />
      </div>
      <div className="text-[13px] space-y-0.5">
        {daily.map((ds: any) => {
          const maxMsgs = Math.max(...daily.map((d: any) => d.messages), 1)
          const pct = (ds.messages / maxMsgs) * 100
          return (
            <div key={ds.date} className="flex items-center gap-2">
              <span className="w-[55px] text-[13px]" style={{ color: 'var(--hud-text-dim)' }}>{ds.date}</span>
              <div className="flex-1 h-[4px]" style={{ background: 'var(--hud-bg-hover)' }}>
                <div style={{ width: `${pct}%`, height: '100%', background: 'linear-gradient(90deg, var(--hud-primary-dim), var(--hud-primary), var(--hud-secondary))' }} />
              </div>
              <span className="tabular-nums w-8 text-right text-[13px]" style={{ color: 'var(--hud-text-dim)' }}>{ds.messages}</span>
            </div>
          )
        })}
      </div>
    </Panel>
  )
}

function GrowthDelta({ snapshots }: { snapshots: any[] }) {
  const { t } = useTranslation()
  if (!snapshots || snapshots.length < 2) {
    return (
      <Panel title={t('dashboard.growthDelta')}>
        <div className="text-[13px]" style={{ color: 'var(--hud-text-dim)' }}>
          {snapshots?.length === 1 ? t('dashboard.firstSnapshot') : t('dashboard.noSnapshotsYet')}
        </div>
      </Panel>
    )
  }

  const current = snapshots[snapshots.length - 1]
  const previous = snapshots[snapshots.length - 2]

  const fields = [
    { key: 'sessions', label: t('dashboard.sessions') },
    { key: 'messages', label: t('dashboard.messages') },
    { key: 'tool_calls', label: t('dashboard.toolCalls') },
    { key: 'skills', label: t('tab.skills') },
    { key: 'custom_skills', label: t('dashboard.customSkills') },
    { key: 'memory_entries', label: t('dashboard.memoryEntries') },
    { key: 'user_entries', label: t('dashboard.userEntries') },
    { key: 'tokens', label: t('dashboard.tokens') },
  ]

  // Category diff
  const curCats = new Set(current.categories || [])
  const prevCats = new Set(previous.categories || [])
  const newCats = [...curCats].filter(c => !prevCats.has(c))
  const lostCats = [...prevCats].filter(c => !curCats.has(c))

  return (
    <Panel title={t('dashboard.growthDelta')}>
      <div className="text-[13px]">
        <div className="flex justify-between mb-2" style={{ color: 'var(--hud-text-dim)' }}>
          <span>{snapshots.length} {t('dashboard.snapshots')}</span>
          <span>{previous.timestamp?.slice(0, 10)} → {current.timestamp?.slice(0, 10)}</span>
        </div>
        {fields.map(({ key, label }) => {
          const cur = current[key] || 0
          const prev = previous[key] || 0
          const delta = cur - prev
          if (delta === 0) return (
            <div key={key} className="flex justify-between py-0.5">
              <span style={{ color: 'var(--hud-text-dim)' }}>= {label}</span>
              <span>{cur.toLocaleString()}</span>
            </div>
          )
          return (
            <div key={key} className="flex justify-between py-0.5">
              <span style={{ color: delta > 0 ? 'var(--hud-success)' : 'var(--hud-error)' }}>
                {delta > 0 ? '↑' : '↓'} {label}
              </span>
              <span>
                <span style={{ color: 'var(--hud-text-dim)' }}>{prev.toLocaleString()} → </span>
                <span>{cur.toLocaleString()}</span>
                <span style={{ color: delta > 0 ? 'var(--hud-success)' : 'var(--hud-error)' }}>
                  {' '}({delta > 0 ? '+' : ''}{delta.toLocaleString()})
                </span>
              </span>
            </div>
          )
        })}
        {newCats.length > 0 && (
          <div className="mt-1" style={{ color: 'var(--hud-success)' }}>★ {t('dashboard.newCategories')}: {newCats.join(', ')}</div>
        )}
        {lostCats.length > 0 && (
          <div className="mt-1" style={{ color: 'var(--hud-error)' }}>✗ {t('dashboard.lostCategories')}: {lostCats.join(', ')}</div>
        )}
      </div>
    </Panel>
  )
}

export default function DashboardPanel() {
  const { t } = useTranslation()
  // Two requests: what is quick to read shows the page, the slower rest fills in its places.
  // The second waits for the first, because running both at once slows the first down.
  const { data, error, mutate } = useApi('/dashboard/overview', 30000)
  const { data: details, error: detailsError, mutate: retryDetails } = useApi(data ? '/dashboard/details' : null, 30000)

  // Only show loading on initial load, not during background updates
  if (!data) {
    return (
      <Panel title={t('dashboard.title')} className="col-span-full">
        {error
          ? <LoadFailed onRetry={() => mutate()} />
          : <div className="glow text-[13px] animate-pulse">{t('dashboard.collecting')}</div>}
      </Panel>
    )
  }

  const { state, health, cron, snapshots } = data
  const { memory, user, skills, sessions } = state
  const failed = !details && !!detailsError

  return (
    <>
      <ExecutiveSummary summary={details?.executive_summary} failed={failed} onRetry={() => retryDetails()} />

      {/* Row 1: identity + what I know + what I remember */}
      <Panel title={t('dashboard.overview')}>
        <IdentityBlock state={state} health={health} />
        <WhatIKnow sessions={sessions} skills={skills} />
      </Panel>
      <WhatIRemember memory={memory} user={user} corrections={details?.corrections} sessions={sessions} failed={failed} />
      <WhatISee health={health} services={details?.health.services} failed={failed} />

      {/* Row 2: learning + working on + sleep */}
      <WhatImLearning skills={skills} />
      <WhatImWorkingOn projects={details?.projects} failed={failed} />
      <WhatRunsWhileYouSleep cron={cron} />

      {/* Row 3: how I think + my rhythm + growth delta */}
      <HowIThink sessions={sessions} toolUsage={details?.tool_usage} failed={failed} />
      <MyRhythm sessions={sessions} />
      <GrowthDelta snapshots={snapshots || []} />

    </>
  )
}
