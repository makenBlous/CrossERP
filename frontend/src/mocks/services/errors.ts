export interface FlowErrorOptions {
  code?: string
  status?: number
  details?: unknown
  requestId?: string
}

export class FlowError extends Error {
  readonly code?: string
  readonly status?: number
  readonly details?: unknown
  readonly requestId?: string

  constructor(message: string, options?: FlowErrorOptions) {
    super(message)
    this.name = 'FlowError'
    this.code = options?.code
    this.status = options?.status
    this.details = options?.details
    this.requestId = options?.requestId
  }
}
