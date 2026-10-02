package com.acme.triage;

import com.anthropic.client.AnthropicClient;
import com.anthropic.client.okhttp.AnthropicOkHttpClient;
import com.anthropic.models.messages.Message;
import com.anthropic.models.messages.MessageCreateParams;
import com.anthropic.models.messages.Model;

public class Triage {
    private final AnthropicClient client = AnthropicOkHttpClient.fromEnv();

    public String classify(String ticket) {
        MessageCreateParams params = MessageCreateParams.builder()
            .model(Model.CLAUDE_3_5_HAIKU_LATEST)
            .maxTokens(256L)
            .addUserMessage(ticket)
            .build();
        Message message = client.messages().create(params);
        return message.content().get(0).text().orElseThrow().text();
    }
}
