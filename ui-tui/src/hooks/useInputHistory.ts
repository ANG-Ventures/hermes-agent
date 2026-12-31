import * as inputHistory from '@hermes/shared/prompt-history'
import { useRef, useState } from 'react'

export function useInputHistory() {
  const historyRef = useRef(inputHistory.load())
  const [historyIdx, setHistoryIdx] = useState<number | null>(null)

  return { historyRef, historyIdx, setHistoryIdx, remember: inputHistory.append }
}
