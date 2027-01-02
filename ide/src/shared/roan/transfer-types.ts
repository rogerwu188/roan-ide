/** POST /v1/tasks 的 workspace：git bundle 附件，引用 refs/roan/workspace。 */
export type RoanWorkspaceInput = {
  attachment_id: string
  head: string
  branch: string
  repo: string | null
}

export type RoanWorkspaceConflict = {
  path: string
  /** 结果里那一份的保存位置；结果删除了该文件时为 null。 */
  copy: string | null
}

export type RoanWorkspaceApplied = { files: number; conflicts: RoanWorkspaceConflict[] }

export type RoanPrepareWorkspaceInput = {
  expectedOwner: string
  project: string
  worktreePath: string
  /** 站点能取到的仓库地址；没有时带全部历史。 */
  repo?: string
  draftId?: string
}

export type RoanPrepareWorkspaceResult = RoanChatResult & {
  workspace?: RoanWorkspaceInput
  draftId?: string
}

export type RoanApplyWorkspaceInput = {
  expectedOwner: string
  project: string
  taskId: string
  worktreePath: string
  /** 只查以前的写入结果，不写文件；没写过时 applied 为空。 */
  readOnly?: boolean
}

export type RoanApplyWorkspaceResult = RoanChatResult & { applied?: RoanWorkspaceApplied }

/** 对话附件上传：字节由渲染层读取后交给主进程，主进程申请、直传、确认，返回附件 ID 与草稿 ID。 */
export type RoanChatAttachmentUploadInput = {
  expectedOwner: string
  project: string
  name: string
  mime: string
  bytes: Uint8Array
  /** 同一草稿追加文件时传上一次返回的 draftId。 */
  draftId?: string
}

export type RoanChatAttachmentUploadResult = {
  ok: boolean
  id?: string
  draftId?: string
  errorCode?: string
  errorMsg?: string
}

export type RoanChatInputCopy = {
  expectedOwner: string
  project: string
  taskId: string
  id: string
  draftId?: string
}

export type RoanChatAttachmentRemoveInput = {
  expectedOwner: string
  project: string
  id: string
}

/** 保存任务输出文件：渲染层不传本地路径或链接。 */
export type RoanChatOutputSaveInput = {
  expectedOwner: string
  project: string
  taskId: string
  id: string
}

export type RoanPendingDownload = {
  id: string
  name: string
  size: number
  sha256: string
}

export type RoanChatResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
}

/** 图片产物的预览字节；临时链接留在主进程。 */
export type RoanChatOutputPreviewResult = RoanChatResult & {
  bytes?: Uint8Array<ArrayBuffer>
  mime?: string
}

export type RoanTransferProgress = {
  id: string
  owner: string
  upload: boolean
  bytes: number
  total?: number
  speed: number
  offline: boolean
  /** 上传已被服务端确认；下载不使用。 */
  confirmed?: boolean
  finished: boolean
}

export type RoanTransferApi = {
  onTransferProgress?(listener: (event: RoanTransferProgress) => void): () => void
  /** 建项目前先问站点和文件夹是否可用；站点不支持时返回 WORKSPACE_UNSUPPORTED。 */
  checkWorkspace(
    input: Pick<RoanPrepareWorkspaceInput, 'expectedOwner' | 'worktreePath'>
  ): Promise<RoanChatResult>
  /** 把工作树快照上传成附件。 */
  prepareWorkspace(input: RoanPrepareWorkspaceInput): Promise<RoanPrepareWorkspaceResult>
  /** 把任务结果写进工作树；同一份结果只写一次。 */
  applyWorkspace(input: RoanApplyWorkspaceInput): Promise<RoanApplyWorkspaceResult>
  /** 上传一个对话附件到（新建或已有）草稿；旧版主进程没有此方法。 */
  uploadChatAttachment?(
    input: RoanChatAttachmentUploadInput
  ): Promise<RoanChatAttachmentUploadResult>
  copyChatInput?(input: RoanChatInputCopy): Promise<RoanChatAttachmentUploadResult>
  /** 从未提交的草稿中移除附件。 */
  removeChatAttachment?(input: RoanChatAttachmentRemoveInput): Promise<RoanChatResult>
  pendingChatDownloads?(scope: Omit<RoanChatOutputSaveInput, 'id'>): Promise<RoanPendingDownload[]>
  cancelChatDownload?(input: RoanChatOutputSaveInput): Promise<void>
  saveChatOutput?(
    input: RoanChatOutputSaveInput
  ): Promise<RoanChatResult & { revealToken?: string }>
  /** 读取图片产物用于界面预览，不保存到磁盘；旧版主进程没有此方法。 */
  previewChatOutput?(input: RoanChatOutputSaveInput): Promise<RoanChatOutputPreviewResult>
  revealChatOutput?(token: string): Promise<boolean>
}
