# App consumer reference

The verified consumer was the existing LitLangLearn app at fallback revision f5a4a34f06a70e886e0f337eb527a2ceb12ead07. The requested baseline tag was unverified. Its tools/validate-content.mjs checks authored litlanglearn.content.v1 JSON against the actual app policy and authored story context. The synthetic check passed, rejected a missing option, and passed the intact file again (0/1/0). Database publication is a separate operation.
