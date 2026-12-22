package proxy

import (
	"encoding/json"
	"strings"
)

// textField reads one string property of a JSON object while the object is still arriving.
type textField struct {
	name string
	at   int // how much of the JSON has been read; 0 until the value begins
	done bool
}

// next returns what was added to the text since the last call. content is all that arrived so far.
func (f *textField) next(content string) string {
	if f.at == 0 {
		f.at = valueStart(content, f.name)
	}
	if f.at == 0 || f.done {
		return ""
	}
	end := f.at
	for end < len(content) && !f.done {
		n := 1
		switch content[end] {
		case '"':
			f.done = true
			continue
		case '\\':
			if n = escape(content[end:]); n == 0 {
				content = content[:end] // the rest of it comes with the next piece
			}
		}
		end += n
	}
	var text string
	if json.Unmarshal([]byte(`"`+content[f.at:end]+`"`), &text) != nil {
		f.done = true // not JSON; whoever parses the complete reply will report it
	}
	f.at = end
	return text
}

// escape is the length of the escape sequence at the start of s, with both halves of a surrogate pair.
// It is 0 when s ends too early to tell.
func escape(s string) int {
	switch {
	case len(s) < 2:
		return 0
	case s[1] != 'u':
		return 2
	case len(s) < 6:
		return 0
	case !strings.ContainsRune("dD", rune(s[2])) || !strings.ContainsRune("89abAB", rune(s[3])):
		return 6
	case len(s) >= 7 && s[6] != '\\' || len(s) >= 8 && s[7] != 'u':
		return 6 // half a pair
	case len(s) < 12:
		return 0
	}
	return 12
}

// valueStart finds where the text of a string property begins, or returns 0.
func valueStart(content, name string) int {
	dec := json.NewDecoder(strings.NewReader(content))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return 0
	}
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return 0
		}
		if key == name {
			value := strings.TrimLeft(content[dec.InputOffset():], " \t\r\n:")
			if !strings.HasPrefix(value, `"`) {
				return 0
			}
			return len(content) - len(value) + 1
		}
		var skipped json.RawMessage
		if dec.Decode(&skipped) != nil {
			return 0
		}
	}
	return 0
}
