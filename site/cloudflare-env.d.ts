declare namespace Cloudflare {
  interface Env {
    DB?: D1Database;
    HQ_OWNER_USER_ID?: string;
    HQ_AGENT_SECRET?: string;
    BUCKET?: R2Bucket;
  }
}
