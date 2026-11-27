package main

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/resend/resend-go/v2"
)

func loadEmailSettings(ctx context.Context, db *pgxpool.Pool) (*resend.Client, string, error) {
	var address, domain, encryptedCredentials string
	err := db.QueryRow(
		ctx,
		"SELECT email_address, domain, encrypted_credentials FROM console_emailsettings WHERE id = 1",
	).Scan(&address, &domain, &encryptedCredentials)
	if err != nil {
		if err == pgx.ErrNoRows {
			return nil, "", nil
		}
		return nil, "", fmt.Errorf("query settings: %w", err)
	}

	var credentials struct {
		APIKey string `json:"api_key"`
	}
	if encryptedCredentials != "" {
		payload, err := decryptFernet(encryptedCredentials, os.Getenv("CONSOLE_CREDENTIALS_ENCRYPTION_KEY"))
		if err != nil {
			return nil, "", fmt.Errorf("decrypt email API key: %w", err)
		}
		if err := json.Unmarshal(payload, &credentials); err != nil {
			return nil, "", fmt.Errorf("decode email credentials: %w", err)
		}
	}

	address = strings.TrimSpace(address)
	domain = strings.Trim(strings.TrimSpace(domain), ".")
	if credentials.APIKey == "" || address == "" || domain == "" {
		return nil, "", nil
	}
	if !strings.EqualFold(address[strings.LastIndex(address, "@")+1:], domain) {
		return nil, "", fmt.Errorf("configured sender email address does not match its verified domain")
	}

	return resend.NewClient(credentials.APIKey), address, nil
}

func decryptFernet(token, configuredKey string) ([]byte, error) {
	key, err := decodeURLSafeBase64(strings.TrimSpace(configuredKey))
	if err != nil || len(key) != 32 {
		if configuredKey == "" {
			return nil, fmt.Errorf("CONSOLE_CREDENTIALS_ENCRYPTION_KEY is not configured")
		}
		digest := sha256.Sum256([]byte(strings.TrimSpace(configuredKey)))
		key = digest[:]
	}

	raw, err := decodeURLSafeBase64(token)
	if err != nil {
		return nil, fmt.Errorf("invalid encrypted credential encoding")
	}
	if len(raw) < 73 || raw[0] != 0x80 {
		return nil, fmt.Errorf("invalid encrypted credential token")
	}

	mac := hmac.New(sha256.New, key[:16])
	_, _ = mac.Write(raw[:len(raw)-sha256.Size])
	if !hmac.Equal(mac.Sum(nil), raw[len(raw)-sha256.Size:]) {
		return nil, fmt.Errorf("encrypted credential authentication failed")
	}

	ciphertext := raw[25 : len(raw)-sha256.Size]
	if len(ciphertext) == 0 || len(ciphertext)%aes.BlockSize != 0 {
		return nil, fmt.Errorf("invalid encrypted credential ciphertext")
	}
	block, err := aes.NewCipher(key[16:])
	if err != nil {
		return nil, fmt.Errorf("initialize credential decryption: %w", err)
	}
	plaintext := make([]byte, len(ciphertext))
	cipher.NewCBCDecrypter(block, raw[9:25]).CryptBlocks(plaintext, ciphertext)

	padding := int(plaintext[len(plaintext)-1])
	if padding == 0 || padding > aes.BlockSize || padding > len(plaintext) {
		return nil, fmt.Errorf("invalid encrypted credential padding")
	}
	for _, value := range plaintext[len(plaintext)-padding:] {
		if int(value) != padding {
			return nil, fmt.Errorf("invalid encrypted credential padding")
		}
	}
	return plaintext[:len(plaintext)-padding], nil
}

func decodeURLSafeBase64(value string) ([]byte, error) {
	value = strings.TrimRight(value, "=")
	return base64.RawURLEncoding.DecodeString(value)
}
