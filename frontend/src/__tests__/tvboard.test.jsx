import React from 'react'
import { act, fireEvent, render, waitFor, screen, within } from '@testing-library/react'
import TvBoard from '../TvBoard'
import { CANONICAL_BUILDINGS } from '../lib'
import { vi, beforeEach, afterEach, describe, it, expect } from 'vitest'

const okJson = (data) => Promise.resolve({ ok: true, json: () => Promise.resolve(data) })

const todayAt = (h, m = 0) => {
  const d = new Date()
  d.setHours(h, m, 0, 0)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(h)}:${pad(m)}:00`
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('TvBoard empty state', () => {
  beforeEach(() => {
    global.fetch = vi.fn((url) => {
      if (String(url).includes('/events.json')) return okJson([])
      if (String(url).includes('/calendars.json')) return okJson({})
      return okJson({})
    })
  })

  it('renders Now/Next empty states without crashing', async () => {
    render(<TvBoard onExit={() => {}} />)
    await waitFor(() => expect(global.fetch).toHaveBeenCalled())
    await waitFor(() => {
      expect(screen.getByText(/No classes in progress/i)).toBeTruthy()
      expect(screen.getByText(/No more classes today/i)).toBeTruthy()
    })
  })
})

describe('TvBoard with data', () => {
  beforeEach(() => {
    const events = [
      {
        title: 'Algorithms (laboratory) 2nd year/30221 R. Potolea',
        display_title: 'Algorithms',
        activity_type: 'laboratory',
        year: '2', group: '30221',
        professor: 'R. Potolea',
        room: '40',
        start: todayAt(0, 1),
        end: todayAt(23, 58),
        source: 'h1',
      },
      {
        title: 'AI (lecture) 3rd year A. Groza',
        display_title: 'Artificial Intelligence',
        activity_type: 'lecture',
        professor: 'A. Groza',
        room: 'P03',
        start: todayAt(23, 59),
        end: todayAt(23, 59),
        source: 'h2',
      },
    ]
    global.fetch = vi.fn((url) => {
      if (String(url).includes('/events.json')) return okJson(events)
      if (String(url).includes('/calendars.json')) {
        return okJson({
          h1: { name: 'UTCN - Baritiu - Sala 40', room: '40' },
          h2: { name: 'UTCN - Baritiu - Sala P03', room: 'P03' },
        })
      }
      return okJson({})
    })
  })

  it('shows ongoing event in NOW with its room', async () => {
    render(<TvBoard onExit={() => {}} />)
    await waitFor(() => {
      const card = screen.getByText('Algorithms').closest('.tv-card')
      expect(within(card).getByText('Laboratory')).toBeTruthy()
      expect(card.style.getPropertyValue('--row-accent')).toContain('var(--type-laboratory,')
      expect(screen.getByText('40')).toBeTruthy()
    })
  })

  it('handles partial events (missing professor/room) without crashing', async () => {
    global.fetch = vi.fn((url) => {
      if (String(url).includes('/events.json')) {
        return okJson([{ title: 'Mystery', start: todayAt(0, 1), end: todayAt(23, 58) }])
      }
      return okJson({})
    })
    render(<TvBoard onExit={() => {}} />)
    await waitFor(() => expect(screen.getByText('Mystery')).toBeTruthy())
  })

  it('displays the organizer below the room reservation title', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 11, 10, 14))
    const reservation = {
      title: 'Room reserved', reservation: true, organizer: 'Ana Șerban',
      room: 'P03', start: todayAt(13), end: todayAt(15),
    }
    global.fetch = vi.fn(url => okJson(String(url).includes('/events.json') ? [reservation] : {}))
    render(<TvBoard onExit={() => {}} />)

    const now = within(await screen.findByRole('region', { name: 'Classes in progress' }))
    expect(now.getByText('Room reserved')).toBeTruthy()
    expect(now.getByText('Ana Șerban')).toBeTruthy()
    expect(now.getByText('P03')).toBeTruthy()
  })

  it('reaches and applies the last building using remote keys', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 11, 10, 14))
    const events = [
      { title: 'Rectorat class', building: 'Rectorat', start: todayAt(13), end: todayAt(15) },
      { title: 'Baia Mare class', building: 'CUNBM BABES', start: todayAt(13), end: todayAt(15) },
    ]
    global.fetch = vi.fn(url => okJson(String(url).includes('/events.json') ? events : {}))

    render(<TvBoard onExit={() => {}} />)
    await screen.findByText('Rectorat class')
    const trigger = screen.getByRole('button', { name: 'Building All buildings' })
    expect(document.activeElement).toBe(trigger)

    fireEvent.keyDown(trigger, { keyCode: 13 })
    const list = screen.getByRole('listbox', { name: 'Building' })
    expect(document.activeElement).toBe(within(list).getByRole('option', { name: 'All buildings' }))
    expect(within(list).getAllByRole('option').slice(0, 3).map(option => option.textContent))
      .toEqual(['All buildings', 'Rectorat', 'AIRI'])

    for (const building of CANONICAL_BUILDINGS) {
      fireEvent.keyDown(document.activeElement, { keyCode: 40 })
      expect(document.activeElement.value).toBe(building)
    }
    expect(screen.getByText('Rectorat class')).toBeTruthy()
    expect(document.activeElement).toBe(within(list).getByRole('option', { name: 'CUNBM BABES (Baia Mare)' }))

    fireEvent.keyDown(document.activeElement, { keyCode: 13 })
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(document.activeElement).toBe(trigger)
    expect(screen.getByRole('button', { name: 'Building CUNBM BABES (Baia Mare)' })).toBe(trigger)
    expect(screen.getByText('Baia Mare class')).toBeTruthy()
    expect(screen.queryByText('Rectorat class')).toBeNull()
  })

  it.each(['AIRI', 'UTCN AIRI'])('accepts a pinned %s link and displays AIRI', async (building) => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 11, 10, 14))
    const events = [
      { title: 'Rectorat class', building: 'Rectorat', start: todayAt(13), end: todayAt(15) },
      { title: 'AIRI class', building: 'UTCN AIRI - Artificial Intelligence Research Institute', start: todayAt(13), end: todayAt(15) },
    ]
    global.fetch = vi.fn(url => okJson(String(url).includes('/events.json') ? events : {}))
    const previousUrl = window.location.href
    window.history.replaceState({}, '', `/?tv=1&building=${encodeURIComponent(building)}`)
    try {
      render(<TvBoard onExit={() => {}} />)
      await screen.findByText('AIRI class')
      expect(screen.getByRole('button', { name: 'Building AIRI' })).toBeTruthy()
      expect(screen.queryByText('Rectorat class')).toBeNull()
    } finally {
      window.history.replaceState({}, '', previousUrl)
    }
  })

  it('opens at the pinned building, supports Back, and accepts a pointer selection', async () => {
    const previousUrl = window.location.href
    window.history.replaceState({}, '', '/?tv=1&building=Baritiu%20Electro%20Cluj')
    try {
      global.fetch = vi.fn(() => okJson([]))
      render(<TvBoard onExit={() => {}} />)
      await screen.findByText('No classes in progress')
      const trigger = screen.getByRole('button', { name: 'Building Baritiu Electro Cluj' })

      fireEvent.click(trigger)
      expect(document.activeElement).toBe(screen.getByRole('option', { selected: true }))
      fireEvent.keyDown(document.activeElement, { key: 'ArrowDown' })
      fireEvent.keyDown(document.activeElement, { keyCode: 10009 })
      expect(screen.queryByRole('listbox')).toBeNull()
      expect(document.activeElement).toBe(trigger)
      expect(screen.getByRole('button', { name: 'Building Baritiu Electro Cluj' })).toBe(trigger)

      fireEvent.click(trigger)
      fireEvent.click(screen.getByRole('option', { name: 'All buildings' }))
      expect(screen.getByRole('button', { name: 'Building All buildings' })).toBe(trigger)
      expect(screen.queryByRole('listbox')).toBeNull()
    } finally {
      window.history.replaceState({}, '', previousUrl)
    }
  })

  it('fits each list independently and keeps rotating after its available height changes', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] })
    vi.setSystemTime(new Date(2026, 11, 10, 14))

    const events = Array.from({ length: 5 }, (_, i) => [
      { title: `Now class ${i + 1}`, start: todayAt(13), end: todayAt(15) },
      { title: `Next class ${i + 1}`, start: todayAt(15), end: todayAt(17) },
    ]).flat()
    global.fetch = vi.fn(url => okJson(String(url).includes('/events.json') ? events : {}))

    let nowHeight = 245
    const getComputedStyle = window.getComputedStyle
    vi.spyOn(window, 'getComputedStyle').mockImplementation(element =>
      element.matches('.tv-list') ? { gridAutoRows: '75px', rowGap: '10px' } : getComputedStyle(element)
    )
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
      return { height: this.closest('[aria-label="Classes in progress"]') ? nowHeight : 160 }
    })
    let onListResize
    vi.stubGlobal('ResizeObserver', class {
      constructor(callback) { onListResize = callback }
      observe() {}
      disconnect() {}
    })

    render(<TvBoard onExit={() => {}} />)
    const nowList = within(await screen.findByRole('region', { name: 'Classes in progress' }))
    const nextList = within(screen.getByRole('region', { name: 'Upcoming classes' }))
    expect(nowList.getAllByText(/^Now class /)).toHaveLength(3)
    expect(nextList.getAllByText(/^Next class /)).toHaveLength(2)

    nowHeight = 160
    act(() => onListResize())
    expect(nowList.getAllByText(/^Now class /)).toHaveLength(2)

    act(() => vi.advanceTimersByTime(12_000))
    expect(nowList.getByText('Now class 3')).toBeTruthy()
    expect(nextList.getByText('Next class 3')).toBeTruthy()
  })
})
