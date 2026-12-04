import { describe, expect, it } from 'vitest'
import { agedSeconds } from './useAge'

describe('agedSeconds', () => {
  it('adds elapsed time since response and stays constant without receivedAt', () => {
    expect(agedSeconds(10, 1_000_000, 1_030_000)).toBe(40)
    expect(agedSeconds(10, 1_000_000, 1_000_000)).toBe(10)
    expect(agedSeconds(10, 0, 1_030_000)).toBe(10)
  })

  it.each([null, undefined, -5, Number.NaN])('returns null for invalid base %s', (value) => {
    expect(agedSeconds(value, 1_000_000, 1_030_000)).toBeNull()
  })
})
