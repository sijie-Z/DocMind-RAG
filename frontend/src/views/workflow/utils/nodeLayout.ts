/**
 * 工作流画布节点布局：旧模板/旧存档的 200×100 间距小于节点卡片实际尺寸
 * （约 360×260），会导致相邻节点重叠甚至完全盖住。模板加载时按两列网格
 * 重排；打开旧工作流时只在检测到重叠时做最小位移，保留用户原有布局。
 */
export const NODE_CARD_WIDTH = 360
export const NODE_CARD_HEIGHT = 260
export const NODE_GRID_X = 400
export const NODE_GRID_Y = 300

export interface PositionedNode {
  position?: { x?: unknown; y?: unknown }
  [key: string]: unknown
}

export function resolveNodeOverlaps<T extends PositionedNode>(nodes: T[], relayout = false): T[] {
  const placed: { x: number; y: number }[] = []
  return nodes.map((node, index) => {
    const raw = (node.position || {}) as { x?: unknown; y?: unknown }
    let x = Number(raw.x)
    let y = Number(raw.y)
    if (!Number.isFinite(x) || !Number.isFinite(y)) {
      x = 80 + index * NODE_GRID_X
      y = 140 + (index % 2) * NODE_GRID_Y
    }
    if (relayout) {
      // 两列网格：卡片宽度约 360px，2 列可在常见画布视口内完整显示。
      x = 80 + (index % 2) * NODE_GRID_X
      y = 100 + Math.floor(index / 2) * NODE_GRID_Y
    } else {
      let guard = 0
      while (
        guard++ < 100 &&
        placed.some(
          (p) => Math.abs(p.x - x) < NODE_CARD_WIDTH && Math.abs(p.y - y) < NODE_CARD_HEIGHT
        )
      ) {
        y += NODE_GRID_Y
        if (y > NODE_GRID_Y * 8) {
          y = 140
          x += NODE_GRID_X
        }
      }
    }
    placed.push({ x, y })
    return { ...node, position: { x, y } }
  })
}
