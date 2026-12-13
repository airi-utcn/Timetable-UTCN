import React, { useState } from 'react'
import Icon from './Icon'
import { groupCode, groupYear } from './lib'

export function indexGroups(events) {
  const groups = new Map()
  for (const event of events) {
    if (event.reservation) continue
    const code = groupCode(event.group)
    if (!code) continue
    const inferred = groupYear(code)
    const year = String(event.year || inferred)
    // An old import may have treated a date in an event title as a group.
    if (!year && /^(19|20)\d{2}$/.test(code)) continue
    // A published exception must win even if an inferred entry arrived first.
    if (!groups.get(code) || (groups.get(code) === inferred && event.year))
      groups.set(code, year)
  }
  return groups
}

export default function Groups({ groups, current, onApply, loading, error }) {
  const [input, setInput] = useState(current)
  const [yearFilter, setYearFilter] = useState('')
  const query = groupCode(input)
  const year = groups.get(query) || groupYear(query)
  const complete = groups.has(query) || /^\d{4,6}[A-Z]?$/.test(query)
  const years = [...new Set(groups.values())].filter(Boolean).sort()
  const matches = [...groups.keys()]
    .filter((code) => code.startsWith(query))
    .sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))

  return (
    <section className="groups-page" aria-labelledby="groups-heading">
      <h2 id="groups-heading">Find your group</h2>
      <p>Enter your group number or choose a group below to filter your schedule.</p>
      <form
        className="group-form"
        onSubmit={(event) => {
          event.preventDefault()
          if (complete) onApply(query)
        }}
      >
        <label className="group-input">
          <Icon name="search" size={20} />
          <input
            aria-label="Group number"
            type="search"
            autoComplete="off"
            placeholder="e.g. 30223"
            value={input}
            onChange={(event) => {
              setInput(event.target.value)
              setYearFilter('')
            }}
          />
          <span role="status">
            {year ? 'Year ' + year : complete ? 'Year unavailable' : ''}
          </span>
        </label>
        <button className="btn primary" disabled={!complete}>
          View schedule <Icon name="chevron" size={16} />
        </button>
      </form>
      {current && (
        <button className="text-button" onClick={() => onApply('')}>
          <Icon name="close" size={14} /> Remove group filter ({current})
        </button>
      )}
      <div className="groups-heading">
        <h3>Groups in the next 60 days</h3>
        <select
          aria-label="Study year"
          value={yearFilter}
          onChange={(event) => {
            setYearFilter(event.target.value)
            setInput('')
          }}
        >
          <option value="">All years</option>
          {years.map((y) => <option key={y} value={y}>Year {y}</option>)}
        </select>
      </div>
      {error ? (
        <p role="alert">Couldn’t load groups. You can still enter your group number.</p>
      ) : loading && !groups.size ? (
        <p role="status">Loading groups…</p>
      ) : !matches.length ? (
        <p role="status">
          {complete
            ? 'No classes are listed for this group in the next 60 days. You can still check other dates.'
            : query
              ? 'No matching groups. Check the number or try a shorter prefix.'
              : 'No groups are listed for this period.'}
        </p>
      ) : (
        [...years, ''].map((y) => {
          if (yearFilter && yearFilter !== y) return null
          const codes = matches.filter((code) => groups.get(code) === y)
          if (!codes.length) return null
          return (
            <section className="group-year" key={y}>
              <h4>{y ? 'Year ' + y : 'Year unavailable'}</h4>
              <div className="group-options">
                {codes.map((code) => (
                  <button
                    className="btn"
                    key={code}
                    aria-label={'Group ' + code + (y ? ', Year ' + y : '')}
                    aria-current={code === groupCode(current) || undefined}
                    onClick={() => onApply(code)}
                  >
                    {code}
                    <Icon name={code === groupCode(current) ? 'check' : 'chevron'} size={15} />
                  </button>
                ))}
              </div>
            </section>
          )
        })
      )}
    </section>
  )
}
