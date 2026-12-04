import { createContext, useContext } from 'react'
import type { MiniAppResources } from './resources'

export const ResourceScopeContext = createContext<MiniAppResources | null>(null)
export const useResourceScope = (): MiniAppResources | null => useContext(ResourceScopeContext)
