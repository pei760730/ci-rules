# ci-rules

Reusable CI workflows and generic test orchestration rules.

各 repo 共用的測試規則。這裡只有通用程式與合成樣本；任何專案的資料、檔名、執行紀錄或秘密都不應出現在本 repo。

## 規則

| 事件 | 執行內容 |
| --- | --- |
| Draft PR | 不跑 |
| PR → `main` | 全部測試 |
| PR → `next` | v1 全部測試（尚無 selector，見下方） |
| push 到 `main`／`next`（合併後） | 全部測試；用 `check` 時，內容和已通過的那次完全相同就不重跑 |
| 其他事件或其他 base | 全部測試 |
| `pull_request_target`、`workflow_run` 等特權觸發 | 拒絕執行 |

- 同一 PR 的新推送會取消舊的執行；其他事件互不取消。
- 完整模式沒有任何篩選輸入，並會核對「跑過的＝全部」。
- 只有每個項目都明確回報 `passed` 才算通過。略過、取消、缺結果、零測試都不算。
- 測試檔由 git 追蹤的檔案依樣式展開，同樣內容必得同樣結果。新增的測試檔會自動納入；若沒有任何項目涵蓋它，直接失敗並列出檔名。
- 相對於 base，既有項目不可移除、不可由 `small` 改成 `long`、不可拿掉報告、不可放寬略過數。
- 修改樣式時會逐檔比對：原本列入的測試檔若變成沒有項目涵蓋、涵蓋的項目變少、不再必跑，或不再由樣式帶入指令，就直接失敗並列出檔名，連同檔案一起刪除或改名也一樣。拆分項目而沒有漏檔則可以。
- 分組只由提交內容決定，同樣內容必得同樣分組；不查先前的執行，也不留歷史紀錄。

## 最省的接法：`check`＋`done`

保留自己的測試指令，只多兩步，範例在 [`examples/once.yml`](examples/once.yml)：

- `check`：套用上表規則，並查「這份內容是不是已經在這個 workflow 完整通過過」。是的話 `run` 輸出 `false`，後面的測試步驟全部略過。
- `done`：放最後一步，測試全過才留下紀錄（空檔案，保留 7 天）。

只有同時符合這些才算測過，其餘一律重跑：

- git tree 完全相同，所以 workflow、測試和程式一個字都沒變；
- 同一個 repo、同一個 workflow，由 PR 或 push 觸發；fork 不算；
- GitHub 顯示那一次整輪已結束且成功；
- 這次是第一次執行。手動按重跑、手動觸發、排程，都會真的跑。

查不到、沒權限、回覆異常也都照跑，不會因此變紅。需要 `actions: read` 與 `contents: read`；token 只交給 `check` 這一步。

注意：

- 條件要寫 `!= 'false'`，不要寫 `== 'true'`，這樣沒有答案時仍會測。
- `actions/checkout` 用預設就好，不要加 `ref:`，測試前也不要自己合併或 rebase。`done` 會核對 checkout 的 commit 和檔案；不一致、測試改動了已追蹤的檔案，或沒有 checkout，就不留紀錄。
- 多個 job 時，用一個 `ubuntu-slim` job 跑 `check`，測試 job 寫 `needs: check` 加 `if: ${{ !cancelled() && github.event.pull_request.draft != true && needs.check.outputs.run != 'false' }}`。`done` 整個 workflow 只放一次，放在有 checkout 的測試 job 最後。這種寫法下 `check` 失敗擋不住其他 job，所以不要用在特權觸發。
- 測試 job 被略過時，後面 `needs` 它的 job（例如部署）預設也會跟著被略過。它只能接受兩種結果：測試成功，或 `check` 說不用測而略過；逾時或取消都不行。有幾個測試 job 就重複幾次最後那組條件，要求全部成功的總檢查也用同一個判斷：

  ```yaml
  needs: [check, test]
  if: >-
    ${{ !cancelled() && github.event_name == 'push' && needs.check.result == 'success' &&
    (needs.test.result == 'success' || (needs.test.result == 'skipped' && needs.check.outputs.run == 'false')) }}
  ```
- PR 和 push 要跑一樣的測試。只在 push 才跑的檢查，不要接這個條件，因為 PR 那次沒跑過它。
- Dependabot 的 PR 拿不到 secrets，它的通過不算數，合併後會照跑。
- 只支援 Linux，不支援 `container:` job。Windows 測試放在另一個 job，由 Linux 的 `check` job 決定要不要跑。
- 只跑了一部分測試時（例如只改文件），不要呼叫 `done`。
- 結果會隨日期或外部服務改變的檢查，請另外用排程跑，不要靠合併後那次。

### 用哪種機器

GitHub 每個 job 不滿一分鐘也算一分鐘。整個 job 很短（約一分鐘內）的檢查、提醒和同步，用 `ubuntu-slim`，單價是一般 Linux 的三分之一；它只有一核、最長 15 分鐘，重的測試仍用 `ubuntu-24.04`。能放在同一個 job 的短檢查就不要拆開。

## 使用共用 workflow

1. 複製 [`examples/ci.yml`](examples/ci.yml) 到 `.github/workflows/ci.yml`。
2. 依 [`examples/test-rules.json`](examples/test-rules.json) 建立 `.github/test-rules.json`（路徑固定）。
3. 分支保護：`main` 必要檢查設為 `test-rules / gate-main`，`next` 設為 `test-rules / gate-next`。

觸發條件必須包含 `ready_for_review`。GitHub 會把被略過的必要檢查當成通過，少了它，draft 轉正式時就不會真的測。

PR 若從 `next` 改指向 `main`，需要新推送或重開 PR 才會產生 `gate-main`；在那之前舊的 `gate-next` 不會放行。

### Workflow 介面

`test-rules.yml` 的所有 job 都只需要 `contents: read`，不接受 secrets，也不把 token 傳給規則或測試，也不查先前的執行：合併後一律重跑。

| 輸入 | 預設 | 說明 |
| --- | --- | --- |
| `max-groups` | `1` | `1` 用單一 job；`2`–`20` 是平行測試 job 上限 |
| `timeout-minutes` | `30` | 每個測試 job 的時限 |
| `python-version`／`node-version` | 空 | 留空就用 runner 內建版本 |

| 情況 | `max-groups: 1` | 分組（實際 N 組） |
| --- | --- | --- |
| PR 或合併後 | 1 個 job | N + 2 個 job（判斷、N 組測試、核對） |
| Draft | 0 | 0 |

單一 job 就是一般的全套測試，只看測試程序的結束碼。分組時，核對在沒有跑過測試的獨立 job 進行，每一組都要有完整結果才通過。

已有固定幾組測試的 repo，把每組寫成一個用 `{files}` 或 `covers` 的項目，並讓 `max-groups` 等於項目數，就會維持一組一個 job，再加一個總檢查。

測試跑在 `ubuntu-24.04`；分組時的判斷與核對跑在 `ubuntu-slim`。

### Manifest

`setup` 是測試前依序執行的指令。`inventory` 是「哪些檔案算測試檔」的樣式，請寫寬一點，它負責抓出漏掉的檔案。`units` 是**全部**測試的清單：

| 欄位 | 必填 | 說明 |
| --- | --- | --- |
| `id` | 是 | 英數與 `._/-` |
| `kind` | 是 | `small` 一定跑；`long` 日後可被挑選 |
| `command` | 是 | 參數陣列，不經 shell |
| `files` | 否 | 檔案樣式。`command` 需有一個 `{files}`（一次帶入全部檔案）或 `{file}`（每個檔案各成一個項目，可分到不同組） |
| `covers` | 否 | 指令自己會找測試檔時，用樣式宣告它涵蓋哪些檔案；與 `files` 擇一 |
| `report` | 否 | 指令產生的 JUnit XML，可在 `command` 用 `{report}` 帶入；用 `{file}` 時每個檔案會有各自的檔名。有了它才能發現零測試與略過；沒有就只看結束碼 |
| `max_skips` | 否 | 每個項目允許略過的測試數，預設 `0`，需要 `report` |
| `timeout_minutes` | 否 | 每個項目的時限，`small` 預設 10，`long` 預設 30 |
| `hints` | 否 | 原樣交給 selector 的資料 |

樣式支援 `*`、`?`（不跨資料夾）與 `**`（跨任意層）。樣式沒有對到任何檔案、或 `inventory` 內有檔案沒被任何 `files`／`covers` 涵蓋，都視為錯誤：這時「全跑」其實會漏測，所以不放行。`covers` 是呼叫端的宣告，指令是否真的跑到那些檔案無法代為驗證；能用 `files` 就用 `files`。

## Selector 介面（v1 不含）

v1 不收錄 selector，PR → `next` 一律全跑（`selector_unavailable`）。以下是預留給後續版本 `rules/selector.py` 的介面。

以 `python3 -I rules/selector.py` 執行：stdin 收 request、stdout 回 response，60 秒內以 0 結束。它拿不到 token，也看不到呼叫端的 checkout。

```json
{
  "schema": 1,
  "tree": "<測試內容的 git tree>",
  "base_tree": "<base 的 git tree>",
  "changed_files": [{"path": "web/app.js", "status": "M"}],
  "units": [{"id": "browser", "hints": {"paths": ["web/"]}}]
}
```

```json
{
  "schema": 1,
  "request_digest": "<stdin 原始位元組的 SHA-256>",
  "decision": "select",
  "selected": ["browser"],
  "accounted_files": ["web/app.js"]
}
```

`status` 為 `A`、`M` 或 `D`，改名會拆成 `D` 與 `A`。`accounted_files` 列出 selector 確定理解其影響的檔案，必須與變更檔案完全相同，否則全跑。回覆多欄位、少欄位、雜湊不符、出現未知 id、`decision` 不是 `select`、逾時或失敗，也都全跑。Manifest 或 `.github/` 有變更時不會詢問 selector。

## 信任範圍

能推送呼叫端 repo 分支的人屬於信任範圍：他們可以改寫 workflow，這套規則無法防止。整份 workflow 被刪除時，也只能靠分支保護擋下。

## 版本

| 名稱 | 意義 |
| --- | --- |
| `v1.0.0` | 固定版本，發布後不移動 |
| `v1` | 目前穩定版，經審查後才移動 |
| `v1-next` | 試用版 |

Workflow 會取回與自己同一個 commit 的 `rules/`，不會混用版本。

## 開發

只需要 Python 3.12 以上與 git：

```bash
python3 -m unittest discover -s tests -t . -v
```
