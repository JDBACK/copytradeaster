/** Snap-strip risk ruler (S2.5 input lifecycle + S3.4 motion).
 *
 * Thin React wrapper over RiskRulerController: renders one labelled radio
 * button per backend policy step and delegates scroll/drag/wheel/settle
 * mechanics to the imperative controller. */

import { useEffect, useRef, useState } from 'react'
import { RiskRulerController } from '../riskRulerController'
import { formatRiskPercent } from '../riskView'

/** Horizontal snap ruler: swipe / mouse drag / wheel / arrow keys.
 *  Pure: positions and the active value come from props, no fetching. */
export function RiskRuler({
  steps,
  active,
  onPick,
  disabled = false,
}: {
  steps: string[]
  active: string
  onPick: (fraction: string, opts?: { silent?: boolean }) => void
  /** Frozen while a save is in flight: no re-pick can land mid-POST and get
   *  overwritten by the server response. */
  disabled?: boolean
}) {
  const stripRef = useRef<HTMLDivElement | null>(null)
  const [controller] = useState(
    () => new RiskRulerController({ steps, active, disabled, onPick }),
  )

  useEffect(() => {
    controller.update({ steps, active, disabled, onPick })
  }, [active, controller, disabled, onPick, steps])

  useEffect(() => {
    const strip = stripRef.current
    if (!strip) return
    controller.attach(strip)
    return () => controller.detach()
  }, [controller])

  return (
    <div className="risk-ruler-wrap">
      <div
        ref={stripRef}
        className="risk-ruler"
        role="radiogroup"
        aria-label="Выбор риска"
        aria-disabled={disabled || undefined}
        onScroll={controller.handleScroll}
        onPointerDown={controller.onPointerDown}
        onPointerMove={controller.onPointerMove}
        onPointerUp={controller.onPointerUp}
        onPointerCancel={controller.onPointerCancel}
        onLostPointerCapture={controller.onLostPointerCapture}
        onBlur={(event) => controller.onBlur(event.relatedTarget)}
        onClickCapture={controller.onClickCapture}
        onKeyDown={controller.onKeyDown}
      >
        {steps.map((step) => (
          <button
            key={step}
            type="button"
            role="radio"
            aria-checked={step === active}
            aria-label={formatRiskPercent(step)}
            data-fraction={step}
            tabIndex={step === active ? 0 : -1}
            disabled={disabled}
            className={`risk-tick-btn num${step === active ? ' active' : ''}`}
            onClick={() => controller.tap(step)}
          >
            <span className="risk-tick-mark" aria-hidden />
            <span className="risk-tick-label" aria-hidden>
              {formatRiskPercent(step)}
            </span>
          </button>
        ))}
      </div>
      <div className="risk-ruler-hint tone-muted">Тяните шкалу, чтобы выбрать значение</div>
      <div className="risk-ruler-cursor" aria-hidden />
    </div>
  )
}
