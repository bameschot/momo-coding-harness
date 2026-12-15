# Skill: Mermaid Diagrams

Diagrams as text in Markdown: flowcharts, sequence, class, state and ER diagrams that render on GitHub, GitLab and in most editors. The goal is a diagram that parses the first time and shows the real system.

## Core rules

- Read the code before you draw it. Every box and arrow must match a real module, class, call or table; name them as the code does. Never invent components to fill a diagram.
- Pick the type from the question: how things connect or flow → `flowchart`; who calls whom, in order → `sequenceDiagram`; types and their relations → `classDiagram`; lifecycle of one thing → `stateDiagram-v2`; tables and keys → `erDiagram`.
- One diagram per ` ```mermaid ` fence, and the type keyword is its first line.
- Keep it small: about 15 nodes or 10 messages. Bigger means split it (an overview plus one diagram per part), or group with `subgraph`.
- Label arrows with what happens ("validates", "HTTP POST /orders", "1..*"), not with "uses".
- No colours, `style` or `classDef` unless asked. They break in dark themes and distract.
- Put a one-line caption above the diagram saying what it shows and what it leaves out.

## Syntax traps (the usual reasons a diagram does not render)

- **Quote any label with punctuation:** `A["parse(config)"]`, `B{"retry < 3?"}`. Unquoted `()`, `[]`, `{}`, `:`, `;`, `#`, `<`, `>` or `"` end the label early. Inside quotes, write `#quot;` for a double quote.
- **Node ids are plain words:** `authSvc`, `db1`. No spaces, dots, dashes or reserved words. Put the readable name in the label: `authSvc["auth-service"]`.
- **`end` as a node id or bare label breaks flowcharts and sequences:** write `End`, `done` or `["end"]`.
- **An id starting with `o` or `x` right after a link** is read as a circle or cross edge: `A---oB` is not `A --- oB`. Keep spaces around arrows.
- **Line breaks in labels** are `<br>`, not `\n`.
- **Sequence messages:** keep `;` and `#` out of message text (`#59;` writes a semicolon). Every `alt`, `opt`, `loop`, `par` and `rect` needs its own `end`.
- **`%%` starts a comment** and must be on its own line.

## Flowchart

```mermaid
flowchart LR
    client["Browser"] -->|"POST /api/submit"| web["web/server.py"]
    web --> ctl["Controller.submit"]
    ctl --> h["Harness.send"]
    h -->|"chat()"| llm[("LLM server")]
    subgraph tools ["Tool calls"]
        disp["dispatcher"] --> fs["read_file / edit_file"]
    end
    h --> disp
```

Directions: `TD` (top-down) for hierarchies and pipelines, `LR` for request paths. Shapes: `[box]`, `(rounded)`, `{decision}`, `[(database)]`, `((circle))`, `[[subroutine]]`. Links: `-->` arrow, `---` line, `-.->` dotted, `==>` thick, `-->|label|` with a label.

## Sequence diagram

```mermaid
sequenceDiagram
    participant U as User
    participant H as Harness
    participant M as Model
    U->>H: message
    loop until a text-only reply
        H->>+M: chat(messages, tools)
        M-->>-H: tool calls
        H->>H: run tools
    end
    alt reply is empty
        H-->>U: retry note
    else
        H-->>U: answer
    end
    Note over H,M: context is compacted when full
```

`->>` call, `-->>` reply, `-x` failed call, `+`/`-` after the arrow activates and deactivates. Name participants once with `participant X as Long name`.

## Class diagram

```mermaid
classDiagram
    class LLMClient {
        <<abstract>>
        +str model
        +chat(messages, tools) ChatResponse
        +supports_vision() bool
    }
    LLMClient <|-- OllamaClient
    LLMClient <|-- LlamaCppClient
    Harness o-- "1" LLMClient : client
    Harness *-- "many" Tool
```

Relations: `<|--` inherits, `*--` owns (composition), `o--` has (aggregation), `-->` refers to, `..>` depends on, `..|>` implements. Generics use tildes: `List~Tool~`. Show only the members the reader needs.

## State diagram

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Running : send
    Running --> Waiting : ask_user
    Waiting --> Running : answer
    Running --> Idle : done / cancel
    Running --> [*] : crash
```

## ER diagram

```mermaid
erDiagram
    CUSTOMER ||--o{ ORDER : places
    ORDER ||--|{ ORDER_LINE : contains
    PRODUCT ||--o{ ORDER_LINE : "appears in"
    ORDER {
        int id PK
        int customer_id FK
        string status
    }
```

Cardinality: `||` exactly one, `o|` zero or one, `}|` one or more, `}o` zero or more. Attributes are `type name`, then `PK`, `FK` or `UK`.

## Checking a diagram

- Re-read it against the traps above: quoted labels, plain ids, no bare `end`, every block closed.
- If the project already has the Mermaid CLI (`npx mmdc --version` succeeds, or `mmdc` is on the PATH), render it to check: `mmdc -i diagram.mmd -o /tmp/diagram.svg`. A parse error names the line. Don't install it without asking: it pulls in a headless browser.
- In a Markdown file, put the diagram next to the text that explains it. Keep a diagram of code in the repository, so it is updated together with the code.
