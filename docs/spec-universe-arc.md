# SPEC · 空间视图改版：只画活物 + 历史沉成残骸弧带（方案 A 过滤 + 方案 C 视觉）

> 用户已定：**视觉用 C（残骸弧带），交互用弹层**。
> 现有问题：画布上 40 个对象（15 会话 + 9 Run + 15 卫星），只增不减，且会话与 Run 混在同一批轨道。

---

## 1. 画什么、不画什么（核心规则）

| 对象 | 画在画布上 | 条件 |
|---|---|---|
| 节点星 | ✅ | 全部 |
| **会话行星** | ✅ | `lastTurnAt` 在 **24 小时内**，**最多 6 颗**（按时间倒序取前 6） |
| **Run 行星** | ✅ | `status` 为 `running`/`queued`；**或**结束时间在 **30 分钟内**（最多 3 颗） |
| Task 卫星 | ✅ | 只画上述 Run 的卫星 |
| **其余全部** | ❌ | 计入弧带数量 |

> 判断"结束时间"用 run 的 `updatedAt`（或 `finishedAt`，有就用），不要再请求新接口。

**弧带计数** = 被隐藏的会话数 + 被隐藏的 Run 数。

## 2. 弧带怎么画（从样例搬，不要重新发明）

源文件：`docs/nebula-arc-sample.html` 的 `drawDebrisArc(ctx, opts)`（约 :1359）。

新建 `src/components/universe/nebulaArc.ts`，导出两个函数：

```ts
export interface ArcGeometry {
  cx: number; cy: number          // 世界坐标圆心
  radius: number                  // 弧带中线半径
  width: number                   // 弧带宽度（默认 110）
  startAngle: number              // 弧度
  endAngle: number
  count: number
  hover: number                   // 0..1 悬停强度
}

export function drawDebrisArc(ctx: CanvasRenderingContext2D, g: ArcGeometry, time: number): void
export function hitDebrisArc(x: number, y: number, g: ArcGeometry): boolean
```

几何规则：

- 位置：世界坐标 **2–5 点钟方向**（即 startAngle ≈ 0.15π，endAngle ≈ 0.95π），圆心随画布平移缩放
- 半径：`radius = max(最外行星轨道半径 + 60, 380)`
- **弧长随数量增长**：`count < 50 → 100°`，`50–199 → 140°`，`>= 200 → 180°`（以 endAngle 增长）
- 宽度 110
- 不透明度：**基础 0.5**，hover 时升到 0.75 并在末端浮出「历史 · N →」
- `count === 0` 时**不画**

**必须保留的细节**（从样例搬）：外侧辉光衰减、主尘带厚薄起伏 + 2–4 处断裂、开普勒流纹、内侧暗尘吸收带、受照内缘亮边、星尘团、数字标注。

性能：**把弧带烘焙到离屏 Canvas 缓存**（`OffscreenCanvas` 或普通 canvas 都行），只在 `count` 档位变化或尺寸变化时重绘，每帧只做 `drawImage` + 轻微漂移。**不允许每帧重算噪声。**

## 3. 层级与"不抢戏"

绘制顺序（从后到前）：

```
引力井点阵 → 弧带 → 轨道线 → 会话行星 → Run 行星 → 卫星 → 粒子/涟漪 → 选中态
```

硬约束：弧带的**任何像素亮度都不得高于绿色 Run 环的平均亮度**。搬样例里那套压暗参数（场景 alpha 0.5、尘点亮度 0.5×）。

## 4. 交互

- **悬停**：弧带 `hover` 0→1 缓动（200ms），亮度升、末端显示「历史 · N →」，鼠标变手型
- **点击**：打开**历史面板**（下一节），不劫持镜头、不缩放
- 悬停判定用 `hitDebrisArc`（极坐标：角度在弧段内 && 半径在 `radius ± width/2 ± 8px` 容差内）
- 拖拽画布时**不要**触发 hover 判定

## 5. 历史面板

复用现有弹层容器（和点行星弹出来的那个同样的视觉），内容：

```
历史 · 20                    [×]
[ 全部 ] [ 成功 ] [ 失败 ] [ 取消 ]     ← 筛选 chips
────────────────────────────
Run · 标题A            成功   2 小时前
Run · 标题B            取消   昨天
会话 · 某标题           —      3 天前
...
```

- 数据来源：`listRuns(50)` 的**全部**结果（不受画布过滤影响）+ `fleet.sessionsByKey` 的全部会话
- 排序：时间倒序
- Run 行点击 → 展开显示任务列表（复用现有 `getRun` 懒加载），任务带「打开会话」
- 会话行点击 → `openNotifiedSession`
- 最多渲染 100 行，超出显示「仅显示最近 100 条」

## 6. 禁止

- ❌ 不改 `backend/**`、`agent-node/**`
- ❌ 不新增依赖
- ❌ 不用裸 px 字号（`test:font-scale` 会挂）
- ❌ 不重写现有渲染器的引力井/行星/相机逻辑
- ❌ 不 commit

## 7. 门禁

```bash
npm run test:fleet        # 95/95
npm run test:font-scale   # 裸 px = 0
npm run build             # 成功
```

## 8. 报告

```
## 改动文件
## 过滤规则落在哪个函数（文件:行号）
## 弧带烘焙与命中（文件:行号）
## 面板与筛选（文件:行号）
## 门禁实际输出
## 与 SPEC 不一致之处
```
