//go:build !linux

package main

import "errors"

func childLimits() error { return errors.New("process limits require Linux") }
