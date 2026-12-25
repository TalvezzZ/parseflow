import { useId, useRef, useState } from 'react'
import * as Select from '@radix-ui/react-select'
import './service-select.css'

export type ServiceSelectOption = { value: string; label: string; disabled?: boolean }
type Props = {
  label: string
  value: string
  onValueChange: (value: string) => void
  options: ServiceSelectOption[]
  name?: string
  descriptionId?: string
  disabled?: boolean
}

// Radix reserves the empty item value for its placeholder. Map the common
// "all" filter value at the UI boundary without changing the API value.
const emptyValue = '__service_select_empty__'

export function ServiceSelect({ label, value, onValueChange, options, name, descriptionId, disabled }: Props) {
  const id = useId()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const tabTarget = useRef<HTMLElement | null>(null)
  const pageZoom = open ? Number.parseFloat(getComputedStyle(document.documentElement).zoom) || 1 : 1
  const closeForTab = (backwards: boolean) => {
    const controls = Array.from(document.querySelectorAll<HTMLElement>('button, a[href], input, select, textarea, summary, [tabindex="0"]'))
      .filter((element) => !element.closest('[data-radix-popper-content-wrapper]') && !element.hasAttribute('disabled') && element.tabIndex >= 0 && element.getClientRects().length > 0)
    const index = controls.indexOf(trigger.current!)
    tabTarget.current = controls[index + (backwards ? -1 : 1)] || trigger.current
    setOpen(false)
  }
  return <Select.Root name={name} value={value || emptyValue} disabled={disabled} open={open} onOpenChange={setOpen}
    onValueChange={(next) => onValueChange(next === emptyValue ? '' : next)}>
    <Select.Trigger ref={trigger} id={id} className="service-select-trigger" aria-label={label} aria-describedby={descriptionId}>
      <Select.Value />
      <Select.Icon className="service-select-arrow" aria-hidden="true">⌄</Select.Icon>
    </Select.Trigger>
    <Select.Portal>
      <div className="service-select-portal" style={{ zoom: 1 / pageZoom }}>
      <Select.Content aria-label={`${label}选项`} className="service-select-panel" position="popper" align="start" sideOffset={6} collisionPadding={12}
        onKeyDown={(event) => {
          if (event.key === 'Tab') { event.preventDefault(); closeForTab(event.shiftKey) }
        }}
        onCloseAutoFocus={(event) => {
          if (tabTarget.current) {
            event.preventDefault()
            tabTarget.current.focus()
            tabTarget.current = null
          }
        }}>
        <Select.ScrollUpButton className="service-select-scroll" aria-label="向上滚动选项">⌃</Select.ScrollUpButton>
        <Select.Viewport className="service-select-options" tabIndex={0} role="group" aria-label={`${label}选项列表`}>
          {options.map((option) => <Select.Item className="service-select-option" key={option.value}
            value={option.value || emptyValue} disabled={option.disabled} textValue={option.label}>
            <Select.ItemText>{option.label}</Select.ItemText>
            <Select.ItemIndicator className="service-select-check" aria-hidden="true">✓</Select.ItemIndicator>
          </Select.Item>)}
        </Select.Viewport>
        <Select.ScrollDownButton className="service-select-scroll" aria-label="向下滚动选项">⌄</Select.ScrollDownButton>
      </Select.Content>
      </div>
    </Select.Portal>
  </Select.Root>
}
