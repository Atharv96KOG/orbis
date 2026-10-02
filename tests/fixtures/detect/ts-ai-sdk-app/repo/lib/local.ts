import { createOpenAICompatible } from "@ai-sdk/openai-compatible";
import { generateText } from "ai";

const local = createOpenAICompatible({ name: "local", baseURL: "http://localhost:11434/v1" });

export const draft = (prompt: string) => generateText({ model: local("llama3.1"), prompt });
