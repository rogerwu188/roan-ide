import React from 'react'
import { cn } from '@/lib/class-names'
import {
  chipStyle,
  labelChipColors
} from '@/components/github-project/cells/project-cell-chip-colors'

export function GitHubLabelChip({
  name,
  color,
  title,
  className
}: {
  name: string
  color?: string
  title?: string
  className?: string
}): React.JSX.Element {
  return (
    <span
      title={title}
      className={cn(
        'inline-flex items-center rounded-full px-1.5 py-0.5 text-3xs font-medium leading-none text-[var(--github-project-chip-fg-light)] dark:text-[var(--github-project-chip-fg-dark)]',
        className
      )}
      style={chipStyle(labelChipColors(color ?? ''))}
    >
      {name}
    </span>
  )
}
