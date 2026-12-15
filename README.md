# ColdFusion API inference

`cf_api.py` reads a server-rendered ColdFusion file and proposes the HTTP endpoints a JavaScript app would call instead. It looks at URL and form inputs, queries, stored procedures, and form posts, then separates the data loaded on page render from the writes the form performs.

The file is usually a `.cfm`. A `.cfc` works too.

## Run it

From this directory:

```bash
python3 cf_api.py page.cfm
```

The second argument is the folder to write into:

```bash
python3 cf_api.py page.cfm /path/to/output
```

That writes `page.api.md` in that folder. Add `--json` and the same folder gets `page.api.json`. Leave the folder off, or pass `/docs` or `\docs`, and the file goes in a `docs` folder next to `page.cfm`. `--out report.md` writes one named file. `--stdout` prints instead of writing a file.

On Windows, use `python` in place of `python3`.

## What it proposes

An edit page that loads one row and posts a change becomes two calls:

```text
GET /items/{id}
  Load one row from items for the page.
  Path: id (integer, default 0, url.id)
  Returns: item: id, title, status

PUT /items/{id}
  Update the row in items from the form.
  Path: id (integer, default 0, url.id)
  Body: title (string, form.title)
```

The path comes from the main query's table. `items` stays `items`. An id-style URL parameter that query uses (`id`, `itemId`) becomes `/{id}`. Other URL parameters, and form fields a search form actually filters on, become the query string.

Writes follow the SQL verb: `INSERT` is `POST`, `UPDATE` is `PUT`, `DELETE` is `DELETE`. An insert and an update of the same table are two endpoints that share the form body. Submit buttons are left off the body.

Branches chosen by a form or URL variable are endpoints too. `url.action eq "save"`, `form.mode eq "delete"`, a `cfswitch` on those variables, and a submit button such as `form.btnDelete` each become a call. The report names the variable under **When**. `view`, `list`, and `edit` stay on the GET. A folder include such as `actions/#url.action#.cfm` is read file by file, and each file is that action.

A branch that tests a form or URL field is shown while the tool runs, with that ColdFusion, and the question **Should this be an API endpoint?** That includes cancel and delete, such as `<cfif form.cnclBtn>`, `<cfif form.cancel>`, and `<cfif url.action eq "delete">`, even when a method is already guessed. Answer `y` and it asks for the HTTP method and path. Pressing Enter keeps the suggestion. Pressing Enter on the question leaves that branch out. If the terminal cannot ask, those branches are written under **Possible endpoints** with the code. A check that only tests the record id, such as `url.id`, stays a path parameter. A form field is still asked about when its name ends in `ID`.

A method call that passes several form or URL values, and whose name is not already get, list, save, or delete, is shown the same way. A list stays a GET whose filters are query parameters. A POST or PUT carries the other fields in the body. A GET or PUT for one row keeps the id in the path.

A lookup that does not use the page id, such as a status dropdown, stays on the page GET and is marked so it can become its own GET later.

Relative `cfinclude` files are read in, so a query that lives in an include still counts. A `<cflocation>` is reported as a redirect. A `<cfhttp>` stays a server-side call. `session` is reported as data the API should load from a credential.

On a `.cfc`, public functions become their own endpoints. On a `.cfm`, only `access="remote"` functions do. Private functions are skipped.

## VS Code tasks

The tasks are in `.vscode/tasks.json` at the workspace root. Open a `.cfm` or `.cfc` and run **Tasks: Run Task** from the Command Palette. The working directory is `python_cf_parser` so the scripts can import the parser next to them. On Windows the command is `python`.

`${file}` is the file open in the editor. For the API tasks, the next argument is the output folder. Change `${workspaceFolder}/docs` to the folder you want.

**Infer API endpoints** writes `<filename>.api.md` there. **Infer API endpoints (JSON)** writes `<filename>.api.json` there. The terminal prints the path of the file.

Highlight a block and run **This should be an endpoint**. The terminal asks for the HTTP method and path, then adds that endpoint to the same `.api.md` file. That task is `type: process` so quotes and line breaks in the selection stay intact.

**Dependency tree for this function** is the file tree task. It runs the same `publish_to_confluence.py --tree-only --root-file ${file}` command, and adds `--function-line` with `${lineNumber}` so the walk starts at the function under the cursor. Keep any other arguments the file task uses, including `--source-dir`.

```json
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "Infer API endpoints",
      "type": "shell",
      "command": "python3",
      "args": [
        "cf_api.py",
        "${file}",
        "${workspaceFolder}/docs"
      ],
      "options": {
        "cwd": "${workspaceFolder}/python_cf_parser"
      },
      "windows": {
        "command": "python"
      },
      "group": "build",
      "presentation": {
        "reveal": "always",
        "focus": true,
        "panel": "dedicated",
        "clear": true
      },
      "problemMatcher": []
    },
    {
      "label": "Infer API endpoints (JSON)",
      "type": "shell",
      "command": "python3",
      "args": [
        "cf_api.py",
        "${file}",
        "${workspaceFolder}/docs",
        "--json"
      ],
      "options": {
        "cwd": "${workspaceFolder}/python_cf_parser"
      },
      "windows": {
        "command": "python"
      },
      "presentation": {
        "reveal": "always",
        "focus": true,
        "panel": "dedicated",
        "clear": true
      },
      "problemMatcher": []
    },
    {
      "label": "This should be an endpoint",
      "type": "process",
      "command": "python3",
      "args": [
        "cf_api.py",
        "${file}",
        "${workspaceFolder}/docs",
        "--as-endpoint",
        "${selectedText}"
      ],
      "options": {
        "cwd": "${workspaceFolder}/python_cf_parser"
      },
      "windows": {
        "command": "python"
      },
      "presentation": {
        "reveal": "always",
        "focus": true,
        "panel": "dedicated",
        "clear": true
      },
      "problemMatcher": []
    },
    {
      "label": "Dependency tree for this function",
      "type": "shell",
      "command": "python3",
      "args": [
        "publish_to_confluence.py",
        "--tree-only",
        "--root-file",
        "${file}",
        "--function-line",
        "${lineNumber}"
      ],
      "options": {
        "cwd": "${workspaceFolder}/python_cf_parser"
      },
      "windows": {
        "command": "python"
      },
      "presentation": {
        "reveal": "always",
        "focus": true,
        "panel": "dedicated",
        "clear": true
      },
      "problemMatcher": []
    }
  ]
}
```
