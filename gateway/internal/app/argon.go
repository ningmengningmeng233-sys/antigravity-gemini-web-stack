package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"time"
)

type argonIdentityError struct {
	name string
	id   string
}

func (e *argonIdentityError) Error() string {
	return fmt.Sprintf("Argon model mismatch: upstream reported %q (%s)", e.name, e.id)
}

// argonDisplayNames 是上游对 Argon/Carbon 同一路由各思考档位自报的显示名。
// v4.29 起 Argon 改名为 Carbon，两个名字都接受；但其它模型和 Argon 的错误档位仍然拒绝。
// 当前 mode 8 为避免挂起会带 inner[49]=40，上游因此可能把 Carbon 思考档降为普通档，
// 所以 Carbon 的普通名在各档都接受（与上游 v4.30 的模型表说明一致）。
func argonDisplayNames(think int) []string {
	carbon := []string{"4 Carbon", "Gemini 4 Carbon", "Carbon", "Gemini Carbon"}
	if think == thinkingExtended {
		return append(carbon,
			"4 Argon High", "Gemini 4 Argon High", "Argon High", "Gemini Argon High",
			"4 Carbon High", "Gemini 4 Carbon High", "Carbon High", "Gemini Carbon High",
		)
	}
	if think == thinkingMedium {
		return append(carbon,
			"4 Argon", "Gemini 4 Argon", "Argon", "Gemini Argon",
			"4 Argon Medium", "Gemini 4 Argon Medium", "Argon Medium", "Gemini Argon Medium",
			"4 Carbon Medium", "Gemini 4 Carbon Medium", "Carbon Medium", "Gemini Carbon Medium",
		)
	}
	return append(carbon, "4 Argon", "Gemini 4 Argon", "Argon", "Gemini Argon")
}

// argonThinkFromHeader 从模型 header 下标 15 取思考档位；最小形式没有这一槽，按普通档。
func argonThinkFromHeader(h []any) int {
	if len(h) > 15 {
		if f, ok := h[15].(float64); ok {
			return int(f)
		}
	}
	return thinkingNormal
}

// argonIdentityInLine 检查单行 wrb.fr 帧里的模型身份。
// 返回 found=true 表示这行带有 names 之一的 Argon 身份；err 非 nil 表示这行报的是别的模型或档位。
// 注意：2026-10 起上游在响应帧的 hex 槽位可能固定回 cf41b0e0dd7d53e5（hexFlashLite 占位），
// 只有紧随其后的显示名槽位反映真实模型，因此 hex 槽位接受 hexArgon4 或 hexFlashLite 占位，同时严格核对显示名。
func argonIdentityInLine(line string, names []string) (found bool, err error) {
	var rows [][]json.RawMessage
	if json.Unmarshal([]byte(line), &rows) != nil {
		return false, nil
	}
	for _, row := range rows {
		if len(row) < 3 {
			continue
		}
		var kind, payload string
		if json.Unmarshal(row[0], &kind) != nil || kind != "wrb.fr" || json.Unmarshal(row[2], &payload) != nil {
			continue
		}
		var fields []any
		if json.Unmarshal([]byte(payload), &fields) != nil {
			continue
		}
		// Upstream reports model identity as consecutive top-level slots hex,null,null,name.
		for i := 0; i+3 < len(fields); i++ {
			id, ok := fields[i].(string)
			if !ok || len(id) != 16 || fields[i+1] != nil || fields[i+2] != nil {
				continue
			}
			validHex := true
			for _, c := range id {
				if !strings.ContainsRune("0123456789abcdef", c) {
					validHex = false
					break
				}
			}
			name, ok := fields[i+3].(string)
			if !validHex || !ok {
				continue
			}
			if (id != hexArgon4 && id != hexFlashLite) || (!slices.Contains(names, name) && !argonDynamicNameMatches(name, names)) {
				return false, &argonIdentityError{name: name, id: id}
			}
			found = true
		}
	}
	return found, nil
}

// argonDynamicNameMatches 在保持思考档位边界的前提下，支持 Carbon/Argon 4.x 小版本号升级及 otAQ7b 同槽位动态改名。
func argonDynamicNameMatches(reported string, allowedStatic []string) bool {
	trimmed := strings.TrimSpace(reported)
	if trimmed == "" {
		return false
	}
	// 1. 4.x 小版本号演进（如 "4.1 Carbon High" -> 归一化成 "4 Carbon High" 再对照当前档位允许列表，保住思考档校验）
	norm := trimmed
	hasGemini := false
	if rest, ok := strings.CutPrefix(norm, "Gemini "); ok {
		hasGemini = true
		norm = rest
	}
	if leadingGen4VerRe.MatchString(norm) {
		norm = "4 " + leadingGen4VerRe.ReplaceAllString(norm, "")
		if hasGemini {
			norm = "Gemini " + norm
		}
		if slices.Contains(allowedStatic, norm) {
			return true
		}
	}
	// 2. otAQ7b 权威目录确认 hexArgon4 槽位原地改用了全新代号：核对思考档后缀与动态槽位名
	low := strings.ToLower(trimmed)
	if strings.HasSuffix(low, " high") && !slices.Contains(allowedStatic, "Carbon High") {
		return false
	}
	if strings.HasSuffix(low, " medium") && !slices.Contains(allowedStatic, "Carbon Medium") {
		return false
	}
	return dynamicSlotMatches(hexArgon4, trimmed, 0)
}

var errArgonIdentityMissing = fmt.Errorf("Argon identity missing in upstream response; refusing unverified model")

// absorbArgonIdentity 处理 Argon/Carbon 身份错误。这类错误只在代理已经把上游 HTTP 200
// 正文送回来之后才会出现，描述的是自报模型，不是出口通不通。
//
// stop 为真时调用方必须停掉这个账号上的重试：再发一次，身份还是这份。因此也不能把
// 它记进代理 fail_count，否则 strict_model 关着时几次重试就会把出口熔断，连坐其他账号和模型。
//
// strict 为真且自报名是另一个模型族时，改写成 *ModelDowngradedError，沿用原来的换号与 429。
// strict 为假时保留原来的身份错误：换号冷却仍只由 strict_model 决定。身份缺失没有自报名，
// 不记成降级冷却。
func absorbArgonIdentity(err error, mc ModelConfig, accountID int64, strict bool) (error, bool) {
	var aie *argonIdentityError
	if errors.As(err, &aie) {
		if strict && modelDowngraded(mc, aie.name) {
			return &ModelDowngradedError{Requested: mc.Upstream, Reported: aie.name, AccountID: accountID}, true
		}
		return err, true
	}
	if errors.Is(err, errArgonIdentityMissing) {
		return err, true
	}
	return err, false
}

// errBlamesAccountOrModel 判断错误是否属于账号身份/权限/模型降级/提示词超长/客户端取消，
// 这类错误说明代理隧道本身已经正常通信（或请求本身取消），绝不能计入代理 fail_count 触发熔断。
func errBlamesAccountOrModel(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, errUpstreamFailureReply) ||
		errors.Is(err, errArgonIdentityMissing) ||
		errors.Is(err, errAccountNoGemini) ||
		errors.Is(err, context.Canceled) {
		return true
	}
	var aie *argonIdentityError
	if errors.As(err, &aie) {
		return true
	}
	var mde *ModelDowngradedError
	if errors.As(err, &mde) {
		return true
	}
	var ptl *PromptTooLongError
	return errors.As(err, &ptl)
}

// httpStatusBlamesProxy 判断 StreamGenerate 返回的非 200 HTTP 状态码是否应归咎于代理出口。
// 账号身份/鉴权/权限/配额限流/请求错误（400/401/403/429，且非 Google /sorry 人机封禁）说明代理已成功转发业务响应，
// 绝不连坐把健康代理记 fail_count++ 导致熔断。
func httpStatusBlamesProxy(statusCode int, raw []byte) bool {
	if strings.Contains(strings.ToLower(string(raw)), "google.com/sorry") {
		return true
	}
	switch statusCode {
	case 400, 401, 403, 429:
		return false
	default:
		return true
	}
}

// noteProxyAttempt 把一次生成失败记进代理健康度。身份/降级/账号权限错误、出错话术，以及单轮路径上的
// 空闲超时都不记。ignoreIdle 对应 streamGenerateOnce：首字节已经到达，空闲是上游卡住，
// 不是出口故障。streamGenerateConv 保持原判据（ignoreIdle 为假），真实的连接错误仍记。
func noteProxyAttempt(id int64, pickedOK, identityStop bool, err error, ignoreIdle bool) {
	if identityStop || !pickedOK || err == nil || errBlamesAccountOrModel(err) {
		return
	}
	if ignoreIdle && errors.Is(err, errIdleTimeout) {
		return
	}
	recordProxyResult(id, false, err.Error())
}

func validateArgonIdentity(raw []byte, names []string) error {
	found := false
	for _, line := range strings.Split(string(raw), "\n") {
		ok, err := argonIdentityInLine(line, names)
		if err != nil {
			return err
		}
		found = found || ok
	}
	if !found {
		return errArgonIdentityMissing
	}
	return nil
}

// readModelCheckedBody 对 Argon 请求逐帧校验模型身份后再转发。
//
// 身份确认之前的行先暂存、不回调；第一次在帧里确认是 Argon 时把暂存的行一次放行，
// 之后边读边转发，同时继续检查每一帧。上游对未授权账号会静默降级成别的模型，
// 所以：
//   - 身份始终没出现、或首次出现就不对：一个字都不放行，返回错误；
//   - 放行之后又报了别的模型：立刻停读并返回错误（调用方据此发流错误收尾）。
//     已经发出去的内容收不回来，这是增量转发换首字延迟必须接受的代价。
//
// 实测身份跟首段正文在同一帧（Argon 探针：首帧 1.9s、身份与首字 9.5s、结束 14.6s），
// 所以放行时机就是首字时机，不再要等上游整段生成完。
//
// onLine 为 nil（非流式）时没有转发，照旧读完整段再校验。
func readModelCheckedBody(r io.Reader, onLine func(string) error, start time.Time, status int, modelHeader string) ([]byte, int64, error) {
	return readModelCheckedBodyUsing(r, onLine, start, status, modelHeader, readBody)
}

// readModelCheckedBodyWithIdle retains Argon/Carbon identity checks while enabling v4.30's
// optional stream_idle_timeout_sec watchdog. Closing body interrupts a blocked Read.
func readModelCheckedBodyWithIdle(body io.ReadCloser, onLine func(string) error, start time.Time, status int, modelHeader string, idle time.Duration) ([]byte, int64, error) {
	return readModelCheckedBodyUsing(body, onLine, start, status, modelHeader,
		func(_ io.Reader, onLine func(string) error, start time.Time) ([]byte, int64, error) {
			return readBodyWithIdle(body, onLine, start, idle)
		})
}

func readModelCheckedBodyUsing(r io.Reader, onLine func(string) error, start time.Time, status int, modelHeader string,
	read func(io.Reader, func(string) error, time.Time) ([]byte, int64, error)) ([]byte, int64, error) {
	var h []any
	isArgon := json.Unmarshal([]byte(modelHeader), &h) == nil && len(h) > 4 && h[4] == hexArgon4
	if !isArgon {
		return read(r, onLine, start)
	}
	names := argonDisplayNames(argonThinkFromHeader(h))
	if status != 200 || onLine == nil {
		raw, ttfb, err := read(r, nil, start)
		if err != nil || status != 200 {
			return raw, ttfb, err
		}
		return raw, ttfb, validateArgonIdentity(raw, names)
	}

	var pending []string
	verified := false
	raw, ttfb, err := read(r, func(line string) error {
		ok, lerr := argonIdentityInLine(line, names)
		if lerr != nil {
			return lerr
		}
		if !verified {
			if !ok {
				if line != "" {
					pending = append(pending, line)
				}
				return nil
			}
			verified = true
			for _, p := range pending {
				if cerr := onLine(p); cerr != nil {
					return cerr
				}
			}
			pending = nil
		}
		if line != "" {
			if cerr := onLine(line); cerr != nil {
				return cerr
			}
		}
		return nil
	}, start)
	if err != nil {
		return raw, ttfb, err
	}
	if !verified {
		return raw, ttfb, errArgonIdentityMissing
	}
	return raw, ttfb, nil
}
