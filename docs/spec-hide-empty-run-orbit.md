# 小改：没有 Run 的时候，不要画那条空的绿色 Run 轨道

## 现象

空间视图里有一条绿色圆环轨道（Run 专用）。当没有任何可见 Run 时，它**空着**，
看着像画了一半没画完。

## 改法

`src/components/universe/universeCanvasRenderer.ts:976` 附近，绘制 Run 轨道的代码。

**只在「这颗星上至少有一颗 Run 行星」时才画这条轨道。**

判断方式：遍历 `planets` 里 `starId === star.id && kind === 'run'` 的数量，为 0 就不画。

## 注意

- **不要**改运行轨迹、行星位置计算（`getRunOrbitRadius` 仍然用于定位 Run 行星）
- 只改"要不要画这条线"这一处
- 浅色/深色主题都不用改
- 其它轨道、素球、弧带、波场、待审批视觉全部不要动

## 门禁

```bash
npm run test:fleet && npm run test:font-scale && npm run build
```

不 commit。报告：改了哪几行、门禁输出。
