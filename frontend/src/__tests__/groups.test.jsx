import React from 'react'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import App from '../App'
import { groupDisplay, groupYear, matchesGroup } from '../lib'

beforeEach(() => {
  localStorage.clear()
  window.history.replaceState({}, '', '/?date=2026-11-16&view=day')
  vi.setSystemTime(new Date('2026-11-16T08:30:00'))
  const events = ['30221', '302210', '30432', '30221.1'].map((group, i) => ({
    group,
    title: ['Algorithms', 'Physics', 'AI', 'Databases'][i],
    start: '2026-11-16T10:00:00',
    end: '2026-11-16T12:00:00',
    source: 'room'
  }))
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true,
    json: async () => url.includes('calendars.json') ? { room: { name: '40' } } : events
  })))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  localStorage.clear()
  window.history.replaceState({}, '', '/')
})

it('decodes supported numbers, keeping the published year on each class', () => {
  expect(groupYear('30223')).toBe('2')
  expect(groupYear('302210')).toBe('2')
  expect(groupYear('30311.2')).toBe('1')
  expect(groupYear('23411')).toBe('4')
  expect(groupYear('3022')).toBe('')
  expect(groupYear('99999')).toBe('')
  expect(groupDisplay({ group: '30223' })).toBe('Year 2 • 30223')
  expect(groupDisplay({ year: '3', group: '30229' })).toBe('Year 3 • 30229')
  expect(matchesGroup('302210', '30221')).toBe(false)
  expect(matchesGroup('30221/2', '30221')).toBe(true)
  expect(matchesGroup('30221/2', '30221-2')).toBe(true)
  expect(matchesGroup('30221/2', '30221.1')).toBe(false)
  expect(matchesGroup('30221', '2')).toBe(false)
})

it('browses by year and applies an exact group including its subgroups', async () => {
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  const first = await screen.findByRole('button', { name: 'Group 30221, Year 2' })
  const select = screen.getByLabelText('Study year')
  fireEvent.change(select, { target: { value: '2' } })
  expect(screen.queryByText('30432')).toBeNull()
  fireEvent.click(first)
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('group=30221'))).toBe(true))
  expect(screen.getByRole('button', { name: /10:00.*Algorithms/ })).toBeTruthy()
  expect(screen.getByRole('button', { name: /10:00.*Databases/ })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /10:00.*Physics/ })).toBeNull()
  expect(JSON.parse(localStorage.getItem('utcn-schedule-context')).filters.group).toBe('30221')
  fireEvent.click(screen.getByRole('button', { name: 'group: 30221 · Year 2' }))
  expect(screen.getByRole('button', { name: /10:00.*Physics/ })).toBeTruthy()
})

it('keeps a typed subgroup exact when filtering and sharing the schedule', async () => {
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  fireEvent.change(screen.getByLabelText('Group number'), { target: { value: '30221/1' } })
  await screen.findByRole('button', { name: 'Group 30221.1, Year 2' })
  fireEvent.click(screen.getByRole('button', { name: 'View schedule' }))
  await screen.findByRole('button', { name: /10:00.*Databases/ })
  expect(screen.queryByRole('button', { name: /10:00.*Algorithms/ })).toBeNull()
  expect(screen.queryByRole('button', { name: /10:00.*Physics/ })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Share' }))
  const link = new URL(screen.getByLabelText('Share timetable link').value)
  expect(link.searchParams.get('group')).toBe('30221.1')
})

it('previews the year even for a group without upcoming classes', async () => {
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  const input = screen.getByLabelText('Group number')
  fireEvent.change(input, { target: { value: '302' } })
  expect(screen.getByRole('button', { name: 'View schedule' }).disabled).toBe(true)
  fireEvent.change(input, { target: { value: '30223' } })
  expect(screen.getByText('Year 2')).toBeTruthy()
  await screen.findByText(/No classes are listed for this group/)
  fireEvent.click(screen.getByRole('button', { name: 'View schedule' }))
  expect(screen.getByRole('button', { name: 'group: 30223 · Year 2' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /10:00.*Algorithms/ })).toBeNull()
})

it('checks every supported prefix, year, number and subgroup separator', () => {
  const prefixes = ['301', '302', '303', '304', '314', '20', '21', '22', '23', '24', '38']
  for (const prefix of prefixes) {
    for (const year of '1234') {
      for (let number = 1; number <= 99; number++) {
        const code = prefix + year + number
        expect(groupYear(code)).toBe(year)
        for (const sep of './-') {
          for (let subgroup = 1; subgroup <= 9; subgroup++) {
            const value = code + sep + subgroup
            if (groupYear(value) !== year || !matchesGroup(value, code))
              throw new Error('Failed to resolve subgroup ' + value)
          }
        }
      }
    }
  }
})

it.each([null, '', '  ', '302', '3022', '30201', '30220', '30251', '3022301',
  '30223A', '30223/0', '30223.11', 'x30223', '30223-2-1', '99999', '1987'
])('does not infer a year for %j', (code) => {
  expect(groupYear(code)).toBe('')
})

it.each([
  ['Room 30223', ''],
  ['Group project', ''],
  ['Sala 30223', ''],
  ['Anul III grupa 30223', 'Year 3 • 30223'],
  ['2nd year/group 30223', 'Year 2 • 30223'],
  ['Grupă 30223.2', 'Year 2 • 30223.2'],
  ['Open Day (workshop) – 2026 – Ana Pop', ''],
  ['Academic year 2026/2027', '']
])('uses the same rules in fallback class labels for %s', (title, expected) => {
  expect(groupDisplay({ title })).toBe(expected)
})

it('restores a saved group, follows a shared selection and removes only the group', async () => {
  localStorage.setItem('utcn-schedule-context', JSON.stringify({
    view: 'day', filters: { group: '30432' }
  }))
  window.history.replaceState({}, '', '/')
  const view = render(<App />)
  await screen.findByRole('button', { name: /10:00.*AI/ })
  expect(screen.queryByRole('button', { name: /10:00.*Physics/ })).toBeNull()
  view.unmount()
  window.history.replaceState({}, '', '/?date=2026-11-16&view=day&group=302210&room=40&q=Physics')
  render(<App />)
  await screen.findByRole('button', { name: /10:00.*Physics/ })
  fireEvent.click(screen.getByRole('button', { name: 'Share' }))
  const link = new URL(screen.getByLabelText('Share timetable link').value)
  expect(link.searchParams.get('group')).toBe('302210')
  expect(link.searchParams.get('room')).toBe('40')
  expect(link.searchParams.get('q')).toBe('Physics')
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  expect(screen.getByLabelText('Group number').value).toBe('302210')
  fireEvent.click(screen.getByRole('button', { name: /Remove group filter/ }))
  expect(screen.queryByLabelText('Share timetable link')).toBeNull()
  expect(screen.getByRole('searchbox').value).toBe('Physics')
  const context = JSON.parse(localStorage.getItem('utcn-schedule-context'))
  expect(context.filters).toMatchObject({ group: '', room: '40' })
})

it('distinguishes an empty schedule from a failed group lookup', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => [] })))
  const view = render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  expect(screen.getByText('Loading groups…')).toBeTruthy()
  await screen.findByText('No groups are listed for this period.')
  view.unmount()
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: !url.includes('to=2027-01-15'), status: 503, json: async () => []
  })))
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  await screen.findByRole('alert')
  fireEvent.change(screen.getByLabelText('Group number'), { target: { value: ' 30223/1 ' } })
  expect(screen.getByText('Year 2')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'View schedule' }))
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('group=30223.1'))).toBe(true))
})

it('shows unknown years without guessing and respects published years across duplicates', async () => {
  const data = [
    { group: '30229', year: '2', year_inferred: true }, { group: '30229', year: '3' },
    { group: '30229/2', year: '2', year_inferred: true }, { group: '3011a', year: '1' },
    { group: '99999' }, { group: '1987' }, { year: '2' }
  ]
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true, json: async () => url.includes('calendars') ? {} : data
  })))
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  await screen.findByText('99999')
  expect(screen.queryByText('1987')).toBeNull()
  expect(screen.getAllByText('30229')).toHaveLength(1)
  expect(screen.getByRole('button', { name: 'Group 30229, Year 3' })).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Group number'), { target: { value: '3011a' } })
  fireEvent.click(screen.getByRole('button', { name: 'Group 3011A, Year 1' }))
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('group=3011A'))).toBe(true))
})

it('keeps the group across week, browse, live and day navigation', async () => {
  window.history.replaceState({}, '', '/?date=2026-11-16&view=week&group=30221')
  render(<App />)
  await screen.findByText('Algorithms')
  for (const name of ['Week', 'Browse', 'Live', 'Schedule', 'Day']) {
    fireEvent.click(screen.getByRole('button', { name, exact: true }))
    if (name === 'Live') continue
    expect(screen.getByRole('button', { name: 'group: 30221 · Year 2' })).toBeTruthy()
    const results = within(document.querySelector('.schedule-results'))
    expect(results.getByText('Algorithms')).toBeTruthy()
    expect(results.getByText('Databases')).toBeTruthy()
    expect(results.queryByText('Physics')).toBeNull()
  }
})

it('skips similarly numbered groups and disabled calendars on the next matching day', async () => {
  window.history.replaceState({}, '', '/?date=2026-11-16&view=day&group=30221#sources=room')
  const calendars = { room: { name: '40' }, hidden: { name: '41' } }
  const events = ['302210', '30221', '30221/2'].map((group, i) => ({
    group, source: i === 1 ? 'hidden' : 'room', title: 'Class ' + i,
    start: '2026-11-' + (17 + i) + 'T09:00:00',
    end: '2026-11-' + (17 + i) + 'T10:00:00'
  }))
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true, json: async () => url.includes('calendars') ? calendars : events
  })))
  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Go to next matching day' }))
  expect(screen.getByRole('button', { name: /09:00.*Class 2/ })).toBeTruthy()
  await waitFor(() => expect(fetch.mock.calls.some(([url]) =>
    url.includes('from=2026-11-19&to=2026-11-19&group=30221')
  )).toBe(true))
})

it('keeps reservations out of group lists and finds the next class by activity', async () => {
  window.history.replaceState({}, '', '/?date=2026-11-16&view=day&group=30223&subject=laboratory')
  const events = [
    { title: 'Room reserved', reservation: true, group: '30224', start: '2026-11-16T08:00:00' },
    { title: 'Room reserved', reservation: true, group: '30223', start: '2026-11-16T09:00:00' },
    { title: 'Databases', group: '30223', activity_type: 'laboratory', professor: 'Ana Pop',
      start: '2026-11-17T10:00:00', end: '2026-11-17T12:00:00' }
  ]
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true, json: async () => url.includes('calendars') ? {} : events
  })))
  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Go to next matching day' }))
  const card = screen.getByRole('button', { name: /10:00.*Databases/ })
  expect(card.textContent).toContain('Year 2 • 30223')
  expect(card.textContent).toContain('Ana Pop')
  expect(card.style.getPropertyValue('--event-color')).toContain('--type-laboratory')
  expect(groupDisplay(events[0])).toBe('')
  fireEvent.click(screen.getByRole('button', { name: 'Groups' }))
  fireEvent.change(screen.getByLabelText('Group number'), { target: { value: '' } })
  expect(screen.queryByText('30224')).toBeNull()
  expect(screen.getByRole('button', { name: 'Group 30223, Year 2' })).toBeTruthy()
})
