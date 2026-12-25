import { useState } from 'react'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ServiceSelect } from './ServiceSelect'

const options = [
  { value: '', label: '全部' },
  { value: 'one', label: '第一个选项' },
  { value: 'two', label: '特别长的中文选项名称用于检查文本不会被截断或丢失' },
  { value: 'disabled', label: '暂不可用', disabled: true },
]

function Controlled({ initial = '' }: { initial?: string }) {
  const [value, setValue] = useState(initial)
  return <><ServiceSelect label="状态" value={value} onValueChange={setValue} options={options} /><output data-testid="value">{value || 'empty'}</output></>
}

async function open() {
  const trigger = screen.getByRole('combobox', { name: '状态' })
  fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false, pointerType: 'mouse' })
  await screen.findByRole('listbox')
  return trigger
}

describe('ServiceSelect', () => {
  it('shows selected labels and changes values without exposing empty sentinel', async () => {
    render(<Controlled initial="one" />)
    expect(screen.getByRole('combobox', { name: '状态' })).toHaveTextContent('第一个选项')
    await open()
    fireEvent.click(screen.getByRole('option', { name: '全部' }))
    expect(screen.getByTestId('value')).toHaveTextContent('empty')
    expect(screen.getByRole('combobox', { name: '状态' })).toHaveTextContent('全部')
  })

  it('preserves long option labels and displays disabled options', async () => {
    render(<Controlled />)
    await open()
    const option = screen.getByRole('option', { name: options[2].label })
    expect(option).toHaveTextContent(options[2].label)
    expect(screen.getByRole('option', { name: '暂不可用' })).toHaveAttribute('data-disabled')
    fireEvent.click(option)
    expect(screen.getByTestId('value')).toHaveTextContent('two')
  })

  it('opens with keyboard and restores focus after Escape', async () => {
    const user = userEvent.setup()
    render(<Controlled />)
    const trigger = screen.getByRole('combobox', { name: '状态' })
    trigger.focus()
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('listbox')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('listbox')).not.toBeInTheDocument())
    expect(trigger).toHaveFocus()
  })

  it('uses Home and End to navigate enabled items', async () => {
    const user = userEvent.setup()
    render(<Controlled />)
    screen.getByRole('combobox', { name: '状态' }).focus()
    await user.keyboard(' ')
    const list = await screen.findByRole('listbox')
    await user.keyboard('{End}')
    const lastEnabled = within(list).getByRole('option', { name: options[2].label })
    await waitFor(() => expect(lastEnabled).toHaveFocus())
    await user.keyboard('{Home}')
    await waitFor(() => expect(within(list).getByRole('option', { name: '全部' })).toHaveFocus())
  })

  it('does not open when disabled', async () => {
    const onValueChange = vi.fn()
    render(<ServiceSelect label="状态" value="one" onValueChange={onValueChange} options={options} disabled />)
    const trigger = screen.getByRole('combobox', { name: '状态' })
    expect(trigger).toBeDisabled()
    fireEvent.pointerDown(trigger, { button: 0, pointerType: 'mouse' })
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(onValueChange).not.toHaveBeenCalled()
  })
})
