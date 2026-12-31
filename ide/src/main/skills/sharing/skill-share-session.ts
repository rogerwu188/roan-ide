export type SharingIdentity = {
  session?: () => number
  owner?: () => Promise<string | undefined>
}

/** A failed authorization can resume only after checking the same account on the same site. */
export class SkillShareSession {
  private generation: number | undefined
  private reconnect = false

  private constructor(
    private readonly identity: SharingIdentity,
    private readonly owner: string | undefined,
    generation: number | undefined
  ) {
    this.generation = generation
  }

  static async capture(identity: SharingIdentity): Promise<SkillShareSession> {
    const generation = identity.session?.()
    const owner = await identity.owner?.()
    const session = new SkillShareSession(identity, owner, generation)
    session.assertCurrent()
    return session
  }

  current = (): boolean => this.generation === this.identity.session?.()

  assertCurrent(): void {
    if (!this.current()) {
      throw new Error('skill-share-account-changed')
    }
  }

  requireReconnect(): void {
    this.reconnect = true
  }

  async authorize(): Promise<void> {
    if (this.reconnect && !this.current() && this.owner) {
      const next = this.identity.session?.()
      if (this.owner === (await this.identity.owner?.())) {
        this.generation = next
      }
    }
    this.assertCurrent()
    this.reconnect = false
  }
}
