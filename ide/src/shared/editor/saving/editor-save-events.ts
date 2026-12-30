export const ROAN_EDITOR_SAVE_DIRTY_FILES_EVENT = 'roan:editor-save-dirty-files'
export const ROAN_EDITOR_PREPARE_HOT_EXIT_EVENT = 'roan:editor-prepare-hot-exit'

export type EditorSaveDirtyFilesDetail = {
  claim: () => void
  resolve: () => void
  reject: (message: string) => void
}

export type EditorPrepareHotExitDetail = EditorSaveDirtyFilesDetail
