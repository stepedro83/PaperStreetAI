package main

import "testing"

func TestEnsureAIPrefix(t *testing.T) {
	prefix := getAIMessagePrefix()
	cases := []struct {
		name      string
		in        string
		want      string
		wantAdded bool
	}{
		{
			name:      "adds prefix to plain text",
			in:        "Hello, message received!",
			want:      prefix + " Hello, message received!",
			wantAdded: true,
		},
		{
			name:      "idempotent when prefix already present",
			in:        prefix + " All good",
			want:      prefix + " All good",
			wantAdded: false,
		},
		{
			name:      "normalizes legacy short prefix",
			in:        "[AI Assistant]: Checked.",
			want:      prefix + " Checked.",
			wantAdded: true,
		},
		{
			name:      "handles multiline text",
			in:        "Line 1\nLine 2",
			want:      prefix + " Line 1\nLine 2",
			wantAdded: true,
		},
		{
			name:      "handles leading whitespace",
			in:        "   " + prefix + " Ok",
			want:      prefix + " Ok",
			wantAdded: false,
		},
		{
			name:      "handles empty message",
			in:        "   ",
			want:      prefix,
			wantAdded: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, added := ensureAIPrefix(tc.in)
			if got != tc.want || added != tc.wantAdded {
				t.Fatalf("ensureAIPrefix(%q) = (%q, %t), want (%q, %t)", tc.in, got, added, tc.want, tc.wantAdded)
			}
		})
	}
}
