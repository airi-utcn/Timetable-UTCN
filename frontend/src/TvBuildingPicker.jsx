import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import Icon from './Icon'
import { CANONICAL_BUILDINGS, buildingLabel } from './lib'

const BUILDINGS = ['', ...CANONICAL_BUILDINGS]
const REMOTE_KEY_CODES = {
  13: 'Enter',
  27: 'Escape',
  35: 'End',
  36: 'Home',
  37: 'ArrowLeft',
  38: 'ArrowUp',
  39: 'ArrowRight',
  40: 'ArrowDown',
  461: 'Back', // LG webOS
  10009: 'Back', // Samsung Tizen
}

export function remoteKey(event) {
  return event.key && event.key !== 'Unidentified' ? event.key : REMOTE_KEY_CODES[event.keyCode]
}

function focusOption(list, option) {
  const { top, bottom } = option.getBoundingClientRect()
  const visibleTop = list.getBoundingClientRect().top + list.clientTop
  const visibleBottom = visibleTop + list.clientHeight
  if (top < visibleTop) {
    list.scrollTop -= Math.ceil(visibleTop - top)
  } else if (bottom > visibleBottom) {
    list.scrollTop += Math.ceil(bottom - visibleBottom)
  }
  option.focus({ preventScroll: true })
}

export default function TvBuildingPicker({ value, onChange, buttonRef }) {
  const [open, setOpen] = useState(false)
  const fieldRef = useRef(null)
  const listRef = useRef(null)
  const label = value ? buildingLabel(value) : 'All buildings'

  useLayoutEffect(() => {
    if (!open) return
    const list = listRef.current
    focusOption(list, list.querySelector('[aria-selected="true"]'))
  }, [open])

  useEffect(() => {
    if (!open) return
    const closeOnOutsideClick = (event) => {
      if (!fieldRef.current.contains(event.target)) setOpen(false)
    }
    document.addEventListener('click', closeOnOutsideClick)
    return () => document.removeEventListener('click', closeOnOutsideClick)
  }, [open])

  const closeAndFocusButton = () => {
    setOpen(false)
    buttonRef.current.focus()
  }

  const choose = (building) => {
    onChange(building)
    closeAndFocusButton()
  }

  const handleKeyDown = (event) => {
    const key = remoteKey(event)
    if (key === 'Enter' || key === 'Accept') {
      event.preventDefault()
      if (event.repeat) return
      if (!open) setOpen(true)
      else if (event.target === buttonRef.current) closeAndFocusButton()
      else choose(event.target.value)
      return
    }

    if (!open && (key === 'ArrowUp' || key === 'ArrowDown')) {
      event.preventDefault()
      setOpen(true)
      return
    }
    if (!open) return

    if (key === 'Tab') {
      closeAndFocusButton()
      return
    }
    if (key === 'Escape' || key === 'Back' || key === 'BrowserBack' || key === 'GoBack') {
      event.preventDefault()
      closeAndFocusButton()
      return
    }

    const options = listRef.current.children
    const selected = options[BUILDINGS.indexOf(value)]
    const current = listRef.current.contains(event.target) ? event.target : selected
    let next
    switch (key) {
      case 'ArrowDown':
        next = current.nextElementSibling
        break
      case 'ArrowUp':
        next = current.previousElementSibling
        break
      case 'Home':
        next = options[0]
        break
      case 'End':
        next = options[options.length - 1]
        break
      default:
        return
    }
    event.preventDefault()
    if (next) focusOption(listRef.current, next)
  }

  return (
    <div
      className="field tv-building-field"
      ref={fieldRef}
      onKeyDown={handleKeyDown}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
      }}
    >
      <label id="tv-building-label" htmlFor="tv-building-button">Building</label>
      <button
        type="button"
        className="tv-building-button"
        id="tv-building-button"
        ref={buttonRef}
        autoFocus
        aria-labelledby="tv-building-label tv-building-value"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? 'tv-building-options' : undefined}
        onClick={() => open ? closeAndFocusButton() : setOpen(true)}
      >
        <span id="tv-building-value">{label}</span>
        <Icon name="chevron" size={16} />
      </button>
      {open && (
        <div
          className="tv-building-options"
          id="tv-building-options"
          role="listbox"
          aria-labelledby="tv-building-label"
          ref={listRef}
        >
          {BUILDINGS.map((building) => (
            <button
              key={building}
              type="button"
              role="option"
              value={building}
              aria-selected={value === building}
              tabIndex={-1}
              onClick={() => choose(building)}
            >
              {building ? buildingLabel(building) : 'All buildings'}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
