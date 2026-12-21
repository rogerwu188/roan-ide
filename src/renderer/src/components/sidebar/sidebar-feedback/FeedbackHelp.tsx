import type { JSX } from 'react'

export function FeedbackHelp(): JSX.Element {
  return (
    <dl className="space-y-2 pb-2 text-xs leading-relaxed break-words text-muted-foreground">
      <div>
        <dt className="font-medium text-foreground">报告问题</dt>
        <dd>写明系统、IDE 版本、操作步骤和实际结果。</dd>
      </div>
      <div>
        <dt className="font-medium text-foreground">提出建议</dt>
        <dd>说明想完成的事、遇到的困难和期望的改进。</dd>
      </div>
      <div>
        <dt className="font-medium text-foreground">提交前检查</dt>
        <dd>请遮住截图和文字中的密钥、账号及私有代码，再交给团队支持人员。</dd>
      </div>
    </dl>
  )
}
