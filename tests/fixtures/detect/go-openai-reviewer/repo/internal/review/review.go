package review

import (
	"context"

	"github.com/openai/openai-go"
)

type Reviewer struct{ client openai.Client }

func New() *Reviewer {
	return &Reviewer{client: openai.NewClient()}
}

func (r *Reviewer) Review(ctx context.Context, diff string) (string, error) {
	resp, err := r.client.Chat.Completions.New(ctx, openai.ChatCompletionNewParams{
		Model:    openai.ChatModelGPT4oMini,
		Messages: []openai.ChatCompletionMessageParamUnion{openai.UserMessage(diff)},
	})
	if err != nil {
		return "", err
	}
	return resp.Choices[0].Message.Content, nil
}
