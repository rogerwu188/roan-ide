import { createRoot, type Root } from 'react-dom/client'

type RendererRootHotData = {
  roanRendererRoot?: Root
}

export function getOrCreateRendererRoot(
  container: HTMLElement,
  hotData?: RendererRootHotData
): Root {
  const existingRoot = hotData?.roanRendererRoot
  if (existingRoot) {
    return existingRoot
  }
  const root = createRoot(container)
  if (hotData) {
    hotData.roanRendererRoot = root
  }
  return root
}
