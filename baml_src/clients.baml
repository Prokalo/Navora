// Placeholder only: 02.5 is offline and the runtime refuses live dispatch.
// Provider, model and credentials are chosen by SPEC-003 through trusted configuration, never here.
client<llm> NavoraUnconfigured {
  provider openai-generic
  options {
    base_url "http://127.0.0.1:9/unconfigured"
    api_key "unset"
    model "unset"
  }
}
