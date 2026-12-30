import { cn } from '@/lib/class-names'

/** ROAN 标记「R_」，与 resources/icon-source/mark.svg 一致；内联是为了让 R 跟随 currentColor。 */
export function RoanMark({
  className,
  style,
  label
}: {
  className?: string
  style?: React.CSSProperties
  label?: string
}): React.JSX.Element {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="210 247 604 530"
      className={className}
      style={style}
      {...(label ? { role: 'img', 'aria-label': label } : { 'aria-hidden': true })}
    >
      <g fill="none" strokeLinecap="round" strokeLinejoin="round" strokeWidth="84">
        <path
          d="M294 693 V331 H435 a99 99 0 0 1 0 198 H294 M419 529 L540 693"
          stroke="currentColor"
        />
        <path d="M652 693 H730" stroke="#6F66FF" />
      </g>
    </svg>
  )
}

/** 深色底上的标记，底色取自应用图标；大小、圆角由 className 决定。 */
export function RoanMarkTile({
  className,
  label
}: {
  className?: string
  label?: string
}): React.JSX.Element {
  return (
    <span
      className={cn('flex shrink-0 items-center justify-center text-white', className)}
      style={{ backgroundImage: 'linear-gradient(#171826, #090A10)' }}
    >
      <RoanMark className="h-auto w-[68%]" label={label} />
    </span>
  )
}
