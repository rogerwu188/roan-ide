import type { Tool } from '@modelcontextprotocol/sdk/types.js'

const string = { type: 'string' }
const integer = { type: 'integer', minimum: 0 }
const boolean = { type: 'boolean' }
const file = { file_path: string }
const edit = { old_string: string, new_string: string, replace_all: boolean }

function tool(
  name: string,
  description: string,
  properties: Record<string, object>,
  required = Object.keys(properties)
): Tool {
  return {
    name,
    description,
    inputSchema: { type: 'object', properties, required, additionalProperties: false }
  }
}

export const worktreeTools = [
  tool(
    'Read',
    'Read a text file with line numbers. The first line has offset 1.',
    { ...file, offset: integer, limit: integer },
    ['file_path']
  ),
  tool('Write', 'Write a complete file in the working tree.', { ...file, content: string }),
  tool('Edit', 'Replace exact text in a file.', { ...file, ...edit }, [
    'file_path',
    'old_string',
    'new_string'
  ]),
  tool('MultiEdit', 'Apply exact replacements in order as a single change.', {
    ...file,
    edits: {
      type: 'array',
      items: {
        type: 'object',
        properties: edit,
        required: ['old_string', 'new_string']
      }
    }
  }),
  tool('LS', 'List a directory. Defaults to the open folder.', { path: string }, []),
  tool('Glob', 'Find files using a glob pattern.', { pattern: string, path: string }, ['pattern']),
  tool(
    'Grep',
    'Search files by regular expression.',
    {
      pattern: string,
      path: string,
      glob: string,
      type: string,
      output_mode: { enum: ['files_with_matches', 'content', 'count'] },
      '-A': integer,
      '-B': integer,
      '-C': integer,
      context: integer,
      '-n': boolean,
      '-i': boolean,
      multiline: boolean,
      head_limit: integer,
      offset: integer
    },
    ['pattern']
  ),
  tool(
    'NotebookEdit',
    'Insert, replace or delete a notebook cell.',
    {
      notebook_path: string,
      cell_id: string,
      new_source: string,
      cell_type: { enum: ['code', 'markdown'] },
      edit_mode: { enum: ['replace', 'insert', 'delete'] }
    },
    ['notebook_path', 'new_source']
  ),
  tool(
    'Bash',
    'Run a local shell command in the project directory. Timeout is in milliseconds.',
    {
      command: string,
      description: string,
      timeout: integer,
      run_in_background: boolean
    },
    ['command']
  ),
  tool('BashOutput', 'Read a background command result.', { bash_id: string }),
  tool('KillShell', 'Stop a background command.', { shell_id: string }),
  tool(
    'TaskOutput',
    'Get the output of a background command.',
    { task_id: string, block: boolean, timeout: integer },
    ['task_id']
  ),
  tool('TaskStop', 'Stop a background command by its task ID.', { task_id: string }),
  tool('TodoWrite', 'Update the task list.', {
    todos: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          content: string,
          activeForm: string,
          status: { enum: ['pending', 'in_progress', 'completed'] }
        },
        required: ['content', 'status', 'activeForm']
      }
    }
  })
]
